# USB-Fernanschluss (AURA) protocol notes

These notes describe the FRITZ!Box USB remote connection protocol as far as this bridge uses it.
- **Where they come from:** they were gathered while writing an interoperable client, by testing against FRITZ!OS 7.30 (7580), 8.25 (7530) and 8.51 (6660 Cable) and by studying how the box behaves.
- **What "untested" means:** behaviour the bridge relies on has been exercised on real boxes. Statements marked *(untested)* have not.

AVM does not document this protocol. It can change with any FRITZ!OS update.

## 1. Overview

The box offers USB devices to one client at a time over two channels:

| Channel | Where | Purpose |
|---|---|---|
| Control | UPnP SOAP, `http://<box>:49000/upnp/control/aura`, service `urn:schemas-any-com:service:aura:1`. The device description is at `/aura.xml`; it returns 404 while USB-Fernanschluss is off. | Listing devices, connecting and disconnecting |
| Data | TCP port 2066 on the box, IPv4 only | USB requests (control, bulk, interrupt) and their results |

The data channel is plain TCP: no encryption and no authentication of its own. The box ties a data connection to a device by the client's **IPv4 address**.

## 2. Control channel (SOAP)

| Action | Auth | Arguments → results |
|---|---|---|
| `GetVersion` | none | → `NewServerVersion` (e.g. `0.9.4`), `NewProtocolVersion` (`1.01`) |
| `GetListInfo` | none | → `NewNumber` (devices offered) |
| `GetDeviceByIndex` | none | `NewIndex` → `NewDeviceHandle`, `NewHardwareId`, `NewSerialNumber`, `NewStatus`, `NewClientIP`, … |
| `GetDeviceByHandle` | none | `NewDeviceHandle` → same fields |
| `ConnectDevice` | HTTP Digest | `NewDeviceHandle` |
| `DisconnectDevice` | HTTP Digest | `NewDeviceHandle` |

- **Authenticated actions** need a FRITZ!Box user with the right *FRITZ!Box Einstellungen*. Otherwise the box answers HTTP 401.
- **`NewHardwareId`** has the form `0xVVVV;0xPPPP;0xRRRR`: vendor ID, product ID, bcdDevice.
- **`NewSerialNumber`** is the USB serial number string.
- **`NewStatus`**: `0` means free; non-zero means in use or busy (`1` = connected).
- **`NewClientIP`** is the IPv4 address the device is bound to, or empty.
- **Device handles** count down from 65535.

UPnP errors seen from `ConnectDevice` / `DisconnectDevice`:

| Code | Meaning |
|---|---|
| 714 | No such device handle |
| 718 | The device is in use or bound to a client |
| 719 | No waiting data connection from the caller's IPv4 address, or a disconnect by a different address |
| 701 | The caller's address is unusable (for example IPv6) *(untested)* |

## 3. Data channel framing

All integers are little-endian, and fields are packed without padding.

Every message starts with an 8-byte header:

| Offset | Size | Field |
|---|---|---|
| 0 | u16 | Total length in bytes, header included |
| 2 | u16 | Type. A reply has the request's type with bit 15 set (`| 0x8000`). |
| 4 | u16 | Tag. Chosen by the client and echoed in the reply. |
| 6 | u16 | In requests: flags, normally 0. In replies: status (section 5). |

Messages addressed to an endpoint add a **pipe byte** at offset 8. Their data starts at offset 9.

The pipe byte is `(transfer_type << 4) | endpoint_address`. Bulk is type 2 and interrupt type 3. For example, bulk OUT endpoint `0x01` is pipe `0x21`, and bulk IN endpoint `0x81` is pipe `0xA1`. If the type bits are left at zero, the box mixes up IN and OUT on the same endpoint number, so always set them.

The maximum message size is 8292 bytes. The box closes the connection on longer messages.

## 4. Messages

| Request | Name | Body after the header | Reply |
|---|---|---|---|
| `0x0300` | HELLO | `01 01` (10 bytes total) | `0x8300`, sent only once `ConnectDevice` succeeds (below) |
| `0x0303` | CANCEL | u16 tag of the request to cancel | `0x8303` *(not used by the bridge)* |
| `0x0304` | RESET_DEVICE | none | `0x8304` *(not used by the bridge)* |
| `0x0305` | SET_CONFIGURATION | u8 configuration value | `0x8305`, 8 bytes |
| `0x0306` | SET_INTERFACE | u8 interface, u8 alternate setting | `0x8306` *(not used by the bridge)* |
| `0x0401` | CONTROL | pipe `00`, 8-byte USB setup packet, then OUT data (wLength bytes) for host-to-device requests | `0x8401`: pipe byte, then IN data |
| `0x0402` | BULK_OUT | pipe, payload | `0x8402`: pipe byte, u32 bytes transferred |
| `0x0403` | BULK_IN | pipe, u32 requested length | `0x8403`: pipe byte, data |
| `0x0406` | ENDPOINT_RESET | pipe | `0x8406` (clears a halted endpoint) |
| `0x0407` | ABORT_ENDPOINT | pipe | `0x8407`. Pending requests on that endpoint first complete with status `0x12`. |
| `0x03FF` | NOP | none | none |

**HELLO-ACK (`0x8300`, 36 bytes).** After the 8-byte header come:
- 2 version bytes (`01 01`);
- the 18-byte USB device descriptor;
- a u32 device ID;
- a u16 maximum bulk OUT payload (8192);
- a u16 maximum control transfer size.

**Bulk IN.**
- The box submits one request at a time per endpoint, in order, and keeps any further requests queued. It never polls a device by itself. A client that wants a continuous stream has to keep several BULK_IN requests posted.
- Each reply completes one request, normally with a short USB packet.
- A reply with status `0x01` is a partial chunk, and more replies with the same tag follow.
- Keep the requested length below 8192 bytes. Queued requests of 8192 bytes or more are mishandled by the box.

**Bulk OUT.** Flag `1` at offset 6 marks "more fragments of this transfer follow". The box replies once per transfer.

**Cached descriptors.** GET_DESCRIPTOR requests for the device descriptor and the configuration descriptor are answered from the box's cache, without asking the device.

**Unsolicited messages.** The box never sends any. Unplugging the device, or a `DisconnectDevice`, shows up as the box closing the TCP connection.

## 5. Status codes

| Code | Meaning |
|---|---|
| `0x0000` | OK |
| `0x0001` | Partial bulk IN chunk; more follow with the same tag |
| `0x0011` | USB error: stall, device gone, or similar. On bulk OUT this error is **sticky** until ENDPOINT_RESET. |
| `0x0012` | Cancelled, for example by ABORT_ENDPOINT |
| `0x0013` | Cancel target not found |
| `0x1011` | Not supported or invalid, for example isochronous transfers or a bad endpoint |
| `0x1012` | Busy: ENDPOINT_RESET while requests are pending |
| `0x1013` | Wrong device state |
| `0x1014` | Request too short |
| `0x1017` | No such endpoint |

## 6. Session sequence (what the bridge does)

1. **Find the device.** Anonymous SOAP `GetListInfo` and `GetDeviceByIndex`, matched by vendor/product ID and optionally the serial number. Continue only if `NewStatus` is `0`.
2. **Open the data connection.** TCP connect to `<box>:2066`, then send HELLO `0a 00 00 03 ff ff 00 00 01 01`. The box parks the connection and answers nothing yet. Anything else sent now is discarded.
3. **Connect.** SOAP `ConnectDevice(handle)` with Digest auth, **from the same IPv4 address**. On success, the box sends the HELLO-ACK on the TCP connection. Doing this before step 2 fails with 719.
4. **Find the endpoints.** GET_DESCRIPTOR(configuration): first 9 bytes, then the full `wTotalLength`. From it the bridge picks the interface and the bulk endpoints.
5. **Configure the device.** SET_CONFIGURATION(1) through `0x0305`. This is required in every session, because the box leaves the device unconfigured between sessions.
6. **Clear old errors.** ENDPOINT_RESET on the chosen bulk OUT and IN endpoints. This clears a sticky error left from an earlier session.
7. **Set up the line**, with control transfers on the interface:
   - **CDC-ACM:** SET_LINE_CODING (`21 20`), and SET_CONTROL_LINE_STATE (`21 22`) if DTR/RTS are wanted.
   - **CP210x**, the same requests Linux sends when a program opens the port:
     - IFC_ENABLE (`41 00`, value 1);
     - SET_BAUDRATE (`41 1e`, u32);
     - SET_LINE_CTL (`41 03`, `0x0800` = 8N1);
     - GET_FLOW / SET_FLOW (`c1 14` / `41 13`, 16 bytes), with CTS handshake and XON/XOFF off;
     - SET_MHS (`41 07`, `0x0303` = DTR and RTS on).
   - **FTDI** (not tested on real hardware), like Linux `ftdi_sio`. Requests are `40 xx` with the port in wIndex: 0, or 1, 2, … on multi-port chips.
     - The device descriptor's bcdDevice tells the chip family, which decides the line speed encoding;
     - RESET (`40 00`), SET_LATENCY_TIMER (`40 09`, 16 ms), SET_DATA (`40 04`, `0x0008` = 8N1);
     - SET_BAUD_RATE (`40 03`, divisor in wValue and wIndex), SET_FLOW_CTRL (`40 02`, none);
     - SET_MODEM_CTRL (`40 01`, `0x0303` = DTR and RTS on).
     - Every bulk IN packet starts with 2 status bytes (modem and line status), which the bridge strips.
   - **CH340/CH341** (on real hardware, only the setup of a CH340 version `0x30` is tested, not the data transfer), like Linux `ch341`, with device-level requests:
     - READ_VERSION (`c0 5f`), SERIAL_INIT (`40 a1`);
     - READ_REG of the break register (`c0 95`): chips that stall it have a limited prescaler;
     - WRITE_REG (`40 9a`) of the prescaler and divisor registers (`0x1312`), and of the LCR (`0x2518`, `0xc3` = 8N1) on chip version 0x30 and later;
     - MODEM_CTRL (`40 a4`, inverted bits: `0xff9f` = DTR and RTS on).
8. **Data.** Keep *depth* BULK_IN requests of 4096 bytes posted, and re-post each one as it completes. Send client data as BULK_OUT of up to 8192 bytes.
9. **Health check.** Every 10 seconds, GET_DESCRIPTOR(device) as a cheap round trip through the box. The box answers it from its cache.
10. **Clean stop.**
    - ABORT_ENDPOINT on IN and OUT.
    - For CP210x, SET_MHS `0x0300` (DTR and RTS off) and IFC_ENABLE 0. For FTDI, flow control off and DTR/RTS off. For CH34x, DTR/RTS off.
    - SOAP `DisconnectDevice`. The box then closes the TCP connection and frees the device.

## 7. Box quirks the bridge works around

Seen in tests on FRITZ!OS 8.51:

- **An unclean drop leaves the device bound.** If the client's TCP connection ends without `DisconnectDevice`, for example after a crash or network loss, the box keeps the device bound to the client's IP. `NewStatus` stays non-zero for good; it was still bound after more than 9 minutes. `ConnectDevice` then fails with 718.
- **`DisconnectDevice` after such a drop hangs the box's AURA service.**
  - Port 2066 closes and SOAP calls stop answering.
  - `/aura.xml` still loads, because the web server is separate.
- **Recovery.** In both cases the only remedy is switching USB-Fernanschluss off and on. Through the web API (FRITZ!OS 8.x) that works as follows:
  1. Log in via `/login_sid.lua?version=2`, the PBKDF2 challenge.
  2. `PUT /api/v0/generic/aura` with `{"enabled": "0"}`.
  3. Wait until SOAP stops answering.
  4. `PUT` with `{"enabled": "1", "aura4other": "1", …}`.
  5. Then the device is offered again, free.

  The bridge does this at most once a minute, and only when the device is still bound to its own address (or held by another address for longer than `--steal-after`).
- **FRITZ!OS 7.30 (tested on FRITZ!Box 7580).** AURA server `0.9.4` / protocol `1.01` and `login_sid.lua?version=2` (PBKDF2) work identically to 8.x, and data transfers run reliably over port 2066. However, `/api/v0/generic/aura` does not exist, so the web-API recovery above does not work on FRITZ!OS 7.30. A plain GET returns HTTP 404. With `Content-Type: application/json`, which the bridge sends, the box returns HTTP 200 and puts the 404 in the body (`{"errors":[{…"httpStatusCode":404…}]}`). `FritzWeb.api()` only looks at the HTTP status, so the web UI's login check accepts such a box without a warning. According to the code, `restart_aura()` then logs that it switched USB-Fernanschluss off and on although nothing changed *(untested)*.
- **Health checks must use SOAP.** TCP connections to port 2066 that send no HELLO stay parked on the box. Probing that port leaks connections.
- **Keep IN requests posted.** With only a few BULK_IN requests posted, a device can fill its own buffer before the next request arrives. ESP-IDF's USB-Serial/JTAG driver, for example, drops output after about 50 ms without a host read. The bridge keeps 64 requests posted by default.
- **DTR/RTS on an ESP32.** SET_CONTROL_LINE_STATE changes on an ESP32's USB-Serial/JTAG reset the chip; certain sequences even enter the ROM download mode. The bridge's `auto` setting leaves the lines alone on Espressif devices (USB vendor ID `303a`). Its `--control` port uses this to reset an ESP32 into the bootloader for flashing over the network.
- **DTR on an nRF52840 RCP.** The OpenThread RCP firmware for the nRF52840 dongle (ot-nrf528xx, USB transport) starts reading only when DTR goes on, and sends only while DTR is on. Without SET_CONTROL_LINE_STATE it ignores the host. The bridge's `auto` setting asserts DTR and RTS on every CDC-ACM device except Espressif's. It does not drop them on close: on the nRF, a DTR drop aborts the data endpoints.

## 8. Not covered

- Isochronous transfers: the box answers `0x1011`.
- Interrupt endpoints: the type bits select them, but the bridge does not use them. It ignores CDC notifications.
- RESET_DEVICE, SET_INTERFACE and CANCEL: not needed by the bridge, and untested.
- USB storage and printers: FRITZ!OS offers these through other paths.
