//! USB bulk device presenting CMSIS-DAP v2: one interface per host session (one per port
//! in `multiprobe`, else one) under one serial. Builds the descriptors and runs one
//! command loop per interface, each against its own session of the shared probe.

use embassy_futures::select::{select, select_array};
use embassy_sync::blocking_mutex::raw::NoopRawMutex;
use embassy_sync::mutex::Mutex;
use embassy_usb::driver::{Driver, Endpoint as _, EndpointError, EndpointIn, EndpointOut};
use embassy_usb::types::StringIndex;
use embassy_usb::{Builder, Config, Handler};
use esp_hal::efuse::Efuse;
use esp_hal::otg_fs::{Usb, asynch};
use static_cell::StaticCell;

use crate::dap::{Probe, SESSIONS, commands};

/// USB vendor ID: pid.codes (`1209`).
///
/// `1209:0001` is pid.codes' shared test PID, for private testing only. It is not unique,
/// so other test devices may use it too, and it must not be used on any device that is
/// redistributed, sold or manufactured: such a device needs its own VID/PID here (and in
/// `tools/swdprobe/device.py`, `tools/70-esp32-swd.rules` and `hwtests/dap.py`).
const VID: u16 = 0x1209;
/// USB product ID: pid.codes' shared test PID (see `VID`).
const PID: u16 = 0x0001;
const BULK_MPS: u16 = 64;

/// Interface strings, one per interface: probe-rs needs `CMSIS-DAP` in each.
#[cfg(not(feature = "multiprobe"))]
const IFACE_NAMES: [&str; SESSIONS] = ["CMSIS-DAP v2"];
/// Interface strings, one per interface: probe-rs needs `CMSIS-DAP` in each.
#[cfg(feature = "multiprobe")]
const IFACE_NAMES: [&str; SESSIONS] = {
    const ALL: [&str; 4] = [
        "CMSIS-DAP v2 port 0",
        "CMSIS-DAP v2 port 1",
        "CMSIS-DAP v2 port 2",
        "CMSIS-DAP v2 port 3",
    ];
    let mut names = [""; SESSIONS];
    let mut i = 0;
    while i < SESSIONS {
        names[i] = ALL[i];
        i += 1;
    }
    names
};

/// The probe's serial number: the chip's base MAC as 12 uppercase hex digits, so
/// probes can be told apart. Formats it into static storage, so call this once.
pub fn serial() -> &'static str {
    const HEX: &[u8; 16] = b"0123456789ABCDEF";
    static SERIAL: StaticCell<[u8; 12]> = StaticCell::new();

    let serial = SERIAL.init([0; 12]);
    for (digits, byte) in serial.chunks_mut(2).zip(Efuse::read_base_mac_address()) {
        digits[0] = HEX[usize::from(byte >> 4)];
        digits[1] = HEX[usize::from(byte & 0xF)];
    }
    // Every byte came from `HEX`.
    core::str::from_utf8(serial).unwrap()
}

/// Device-level callbacks: the interface strings and the data-toggle reset.
struct DeviceHandler {
    /// Each interface's string index, in interface order.
    iface_idx: [StringIndex; SESSIONS],
    /// Each interface's bulk endpoint indices (OUT, IN), for resetting their toggles.
    eps: [(usize, usize); SESSIONS],
}

impl Handler for DeviceHandler {
    fn configured(&mut self, configured: bool) {
        if configured {
            for &(ep_out, ep_in) in &self.eps {
                reset_data_toggles(ep_out, ep_in);
            }
        }
    }

    fn get_string(&mut self, index: StringIndex, _lang_id: u16) -> Option<&str> {
        let n = self.iface_idx.iter().position(|&i| i == index)?;
        Some(IFACE_NAMES[n])
    }
}

// Reset the bulk endpoints' data toggles to DATA0, as every SET_CONFIGURATION
// requires. The OTG driver re-enables the endpoints without doing so, so a host
// that re-sends SET_CONFIGURATION to the configured probe (Linux does, on every
// libusb set_configuration()) resets its own toggles but not ours. After an odd
// number of packets each side then discards the other's as retransmissions, and
// the probe answers nothing until a bus reset.
//
// Called from `Handler::configured`, after the driver has re-enabled the
// endpoints and before the request's status stage, so no bulk packet is in flight.
fn reset_data_toggles(ep_out: usize, ep_in: usize) {
    let regs = esp_hal::peripherals::USB0::regs();
    // out_ep(n) / in_ep(n) count from endpoint 1.
    regs.out_ep(ep_out - 1)
        .doepctl()
        .modify(|_, w| w.setd0pid().set_bit());
    regs.in_ep(ep_in - 1)
        .diepctl()
        .modify(|_, w| w.setd0pid().set_bit());
}

/// One CMSIS-DAP v2 interface's pieces: its string index and bulk OUT/IN endpoints.
type Iface<'d, D> = (
    StringIndex,
    <D as Driver<'d>>::EndpointOut,
    <D as Driver<'d>>::EndpointIn,
);

/// Add one vendor-class (FF/00/00) function with a single interface and a bulk OUT/IN
/// pair, as probe-rs expects of a CMSIS-DAP v2 interface.
fn add_interface<'d, D: Driver<'d>>(builder: &mut Builder<'d, D>) -> Iface<'d, D> {
    let idx = builder.string();
    let mut func = builder.function(0xFF, 0, 0);
    let mut iface = func.interface();
    let mut alt = iface.alt_setting(0xFF, 0, 0, Some(idx));
    let ep_out = alt.endpoint_bulk_out(None, BULK_MPS);
    let ep_in = alt.endpoint_bulk_in(None, BULK_MPS);
    (idx, ep_out, ep_in)
}

/// Run the USB device with one CMSIS-DAP v2 interface per session, each served by its
/// own packet loop. Returns only to reboot into the bootloader, and doesn't return then.
pub async fn usb_task(
    usb0: esp_hal::peripherals::USB0<'static>,
    dp: esp_hal::peripherals::GPIO20<'static>,
    dm: esp_hal::peripherals::GPIO19<'static>,
    serial: &'static str,
    probe: &'static Mutex<NoopRawMutex, Probe>,
) -> ! {
    // One max-size packet per OUT endpoint: EP0 plus each interface's bulk OUT.
    const EP_OUT_BUF_LEN: usize = (SESSIONS + 1) * BULK_MPS as usize;
    static EP_OUT_BUF: StaticCell<[u8; EP_OUT_BUF_LEN]> = StaticCell::new();
    static CONFIG_DESC: StaticCell<[u8; 256]> = StaticCell::new();
    static BOS_DESC: StaticCell<[u8; 256]> = StaticCell::new();
    static MSOS_DESC: StaticCell<[u8; 256]> = StaticCell::new();
    static CONTROL_BUF: StaticCell<[u8; 64]> = StaticCell::new();
    static DEVICE_HANDLER: StaticCell<DeviceHandler> = StaticCell::new();

    let usb = Usb::new(usb0, dp, dm);
    let ep_out_buf = EP_OUT_BUF.init([0u8; EP_OUT_BUF_LEN]);
    let driver = asynch::Driver::new(usb, ep_out_buf, asynch::Config::default());

    let mut usb_config = Config::new(VID, PID);
    usb_config.manufacturer = Some("esp32-swd");
    usb_config.product = Some("ESP32-S3 CMSIS-DAP");
    usb_config.serial_number = Some(serial);
    usb_config.max_power = 100;

    let mut builder = Builder::new(
        driver,
        usb_config,
        CONFIG_DESC.init([0; 256]),
        BOS_DESC.init([0; 256]),
        MSOS_DESC.init([0; 256]),
        CONTROL_BUF.init([0; 64]),
    );

    let ifaces: [Iface<'static, asynch::Driver<'static>>; SESSIONS] =
        core::array::from_fn(|_| add_interface(&mut builder));

    let device_handler = DEVICE_HANDLER.init(DeviceHandler {
        iface_idx: ifaces.each_ref().map(|(idx, _, _)| *idx),
        eps: ifaces
            .each_ref()
            .map(|(_, o, i)| (o.info().addr.index(), i.info().addr.index())),
    });
    builder.handler(device_handler);

    let mut usb = builder.build();

    // Run the USB device and the packet loops concurrently. A packet loop returns only
    // when a bootloader command is received; usb.run() never returns (!). On that
    // request, fall through, disable USB cleanly, then reset.
    let mut session = 0;
    let loops = ifaces.map(|(_, ep_out, ep_in)| {
        let l = packet_loop(ep_out, ep_in, probe, session);
        session += 1;
        l
    });
    select(usb.run(), select_array(loops)).await;
    usb.disable().await;
    crate::bootloader::set_and_reset()
}

/// Serve CMSIS-DAP requests on one interface's bulk endpoints, as `session`, locking
/// `probe` per command. Returns only when a request asks to reboot into the bootloader.
async fn packet_loop(
    mut ep_out: impl EndpointOut,
    mut ep_in: impl EndpointIn,
    probe: &Mutex<NoopRawMutex, Probe>,
    session: usize,
) {
    let mut req_buf = [0u8; commands::PACKET_SIZE];
    let mut resp = commands::DapResponse::new();

    loop {
        ep_out.wait_enabled().await;
        probe.lock().await.end_session(session);

        loop {
            resp.clear();

            // Accumulate a full CMSIS-DAP packet, which may span multiple
            // 64-byte USB bulk frames. It ends on a short frame (< 64), or on
            // a full one once the bytes so far make up a whole command:
            // probe-rs sends no ZLP after a request that fills its last frame,
            // so waiting for a short frame would stall that request until the
            // next one arrived and was merged into it. A host that does send
            // the ZLP gets it read as an empty packet, which is ignored.
            let mut n = 0usize;
            let packet_ok = 'read: loop {
                let chunk = (req_buf.len() - n).min(BULK_MPS as usize);
                match ep_out.read(&mut req_buf[n..n + chunk]).await {
                    Ok(got) => {
                        n += got;
                        if got < BULK_MPS as usize
                            || n >= req_buf.len()
                            || commands::request_complete(&req_buf[..n])
                        {
                            break 'read true;
                        }
                    }
                    Err(EndpointError::Disabled) => break 'read false,
                    Err(_) => break 'read true,
                }
            };
            if !packet_ok {
                break;
            }

            let enter_bootloader = probe
                .lock()
                .await
                .process(session, &req_buf[..n], &mut resp);

            if !resp.is_empty() {
                // Send response in 64-byte USB frames; final short frame signals end.
                let mut sent = 0;
                while sent < resp.len() {
                    let end = (sent + BULK_MPS as usize).min(resp.len());
                    ep_in.write(&resp[sent..end]).await.ok();
                    sent = end;
                }
                // A response that fills whole frames needs a ZLP to end it, unless
                // it fills the packet size `DAP_Info` reports: a host reads that
                // many bytes, so the transfer is complete, and a ZLP would be taken
                // as the next response.
                if resp.len().is_multiple_of(BULK_MPS as usize)
                    && resp.len() < commands::PACKET_SIZE
                {
                    ep_in.write(&[]).await.ok();
                }
            }

            if enter_bootloader {
                return;
            }
        }

        // Disabled: a bus reset or SET_CONFIGURATION 0, so the host has gone.
        probe.lock().await.end_session(session);
    }
}
