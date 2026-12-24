//! The board's wiring and parts, from its spec (boards/README.md), and the default SWD
//! clock. `pins.rs` checks the wiring at build time.

/// The SWD pins of one target port, a row of `PORTS` (the spec's `port.N`). Putting a
/// port on the wire moves SPI2 onto its row.
pub struct Port {
    /// SWCLK, SWDIO (driven open-drain through the 100 Ω series resistor) and the pad that
    /// reads SWDIO back, which the SWD driver takes while the port is on the wire.
    pub pins: swd_client::Pins,
    /// Open-drain reset line, if the board brings one out. Without it the port can
    /// only be reset over SWD.
    pub nreset: Option<u8>,
    /// Board enable, if the board has one. Driven high while an interface is routed to
    /// the port.
    pub enable: Option<u8>,
}

/// The chip on a board's current monitor (`current_monitor.model`).
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum InaModel {
    Ina219,
    Ina226,
    Ina228,
}

/// A board's current monitor: an INA chip and the SSD1306 display on one I²C bus.
#[derive(Clone, Copy, Debug)]
pub struct MonitorConfig {
    pub model: InaModel,
    /// I²C clock pin.
    pub scl: u8,
    /// I²C data pin.
    pub sda: u8,
    /// The shunt resistor, in ohms (see docs/hardware.md#current-monitor).
    pub shunt_ohms: f32,
    /// The INA's 7-bit I²C address.
    pub addr: u8,
}

// The port table and the part pins, from the board spec (see build.rs).
include!(concat!(env!("OUT_DIR"), "/board.rs"));

/// Number of target ports.
pub const PORT_COUNT: usize = PORTS.len();

/// Number of CMSIS-DAP USB interfaces, each routed to one port: `ESP32_SWD_INTERFACES` at
/// build time, else as many as the table and the USB controller allow. `pins.rs` checks
/// it.
pub const INTERFACES: usize = match option_env!("ESP32_SWD_INTERFACES") {
    Some(n) => parse_count(n),
    None if PORT_COUNT < MAX_INTERFACES => PORT_COUNT,
    None => MAX_INTERFACES,
};

/// The most CMSIS-DAP interfaces the probe can have: one bulk IN endpoint each, and the
/// ESP32-S3's USB controller has 4 besides EP0.
pub const MAX_INTERFACES: usize = 4;

/// Whether the probe has more than one interface. Every port then needs its own SWCLK and
/// its own nRESET or none.
pub const MULTI_INTERFACE: bool = INTERFACES > 1;

/// Whether a host can move an interface to another port: there are more ports than
/// interfaces.
pub const PORT_SWITCHING: bool = PORT_COUNT > INTERFACES;

/// Whether the build has the port button: one interface over several ports, on a board
/// with a button.
pub const HAS_PORT_BUTTON: bool = INTERFACES == 1 && PORT_COUNT > 1 && PIN_PORT_BUTTON.is_some();

/// Parses a decimal interface count, failing the build on anything else.
const fn parse_count(s: &str) -> usize {
    let bytes = s.as_bytes();
    assert!(
        !bytes.is_empty() && bytes.len() <= 2,
        "ESP32_SWD_INTERFACES must be a number from 1 to 4"
    );
    let mut n = 0;
    let mut i = 0;
    while i < bytes.len() {
        assert!(
            bytes[i].is_ascii_digit(),
            "ESP32_SWD_INTERFACES must be a number from 1 to 4"
        );
        n = n * 10 + (bytes[i] - b'0') as usize;
        i += 1;
    }
    n
}

/// USB D− / D+. Fixed in the chip (the OTG PHY's pads), so editing these moves nothing:
/// they're here so the pin checks keep everything else off them.
pub const PIN_USB_DM: u8 = 19;
pub const PIN_USB_DP: u8 = 20;

/// SWD clock in Hz until a host sets one with `DAP_SWJ_Clock`, and again once its
/// session ends; the background poll runs at it. Must be a speed SPI2 can make exactly
/// (see docs/swd-driver.md#clock-speed); the build checks. A target with a weak SWDIO
/// pull-up may need slower (see docs/hardware.md#swdio-and-the-pull-up).
pub const SWD_DEFAULT_FREQ_HZ: u32 = 2_000_000;

const _: () = assert!(
    swd_client::clock_for(SWD_DEFAULT_FREQ_HZ) == SWD_DEFAULT_FREQ_HZ,
    "SWD_DEFAULT_FREQ_HZ must be a speed SPI2 can make exactly"
);
