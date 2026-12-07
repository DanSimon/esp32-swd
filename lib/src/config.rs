//! Pin assignments and the default SWD clock. Editing a `PORTS` row or a pin constant here
//! is all a remap needs; `pins.rs` checks the result at build time.

/// The SWD pins of one target port, a row of `PORTS`. Putting a port on the wire moves
/// SPI2 onto its row.
pub struct Port {
    pub swclk: u8,
    /// Driven open-drain through the 100 Ω series resistor.
    pub swdio: u8,
    /// Reads SWDIO back. May equal `swdio`, so one pad both drives and reads the line.
    pub swdio_sense: u8,
    /// Open-drain reset line, if the board brings one out. Without it the port can
    /// only be reset over SWD.
    pub nreset: Option<u8>,
    /// Board enable, if the board has one. Driven high while an interface is routed to
    /// the port.
    pub enable: Option<u8>,
}

/// The port table of a single-port build: one row, the default wiring (see
/// docs/hardware.md#pins).
#[cfg(not(feature = "multiport"))]
#[rustfmt::skip]
pub const PORTS: [Port; 1] = [
    Port { swclk: 6, swdio: 5, swdio_sense: 3, nreset: Some(7), enable: None },
];

/// The port table of a `multiport` build, for any interface count. It uses GPIO 8 and 9,
/// the current monitor's I²C, so it builds only without an INA chip. The rules for the
/// table are in docs/multiport.md#the-port-table.
#[cfg(feature = "multiport")]
#[rustfmt::skip]
pub const PORTS: [Port; 4] = [
    Port { swclk: 2,  swdio: 3,  swdio_sense: 3,  nreset: None, enable: None },
    Port { swclk: 1,  swdio: 5,  swdio_sense: 5,  nreset: None, enable: None },
    Port { swclk: 8,  swdio: 9,  swdio_sense: 9,  nreset: None, enable: None },
    Port { swclk: 10, swdio: 11, swdio_sense: 11, nreset: None, enable: None },
];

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

/// Whether the build has the port button: one interface over several ports.
pub const HAS_PORT_BUTTON: bool = INTERFACES == 1 && PORT_COUNT > 1;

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

/// Data pin of the onboard WS2812 status LED (`neopixel` feature). It differs between
/// boards: see docs/hardware.md#status-led.
pub const PIN_NEOPIXEL: u8 = 48;
/// Data pin of the per-port status LED strip (`multiport` with `neopixel`): a chain
/// of `PORT_COUNT` WS2812s, LED *n* showing port *n*, nearest the probe first. `None`
/// builds the probe without one.
#[cfg(feature = "multiport")]
pub const PIN_PORT_LEDS: Option<u8> = Some(12);
/// Momentary switch to GND (internal pull-up) that cycles the one interface to the next
/// port (`HAS_PORT_BUTTON`).
pub const PIN_PORT_BUTTON: u8 = 13;
/// Current-monitor I²C clock and data (`current-monitor` feature), passed to the
/// monitor by `bin`.
pub const PIN_I2C_SCL: u8 = 9;
pub const PIN_I2C_SDA: u8 = 8;
/// USB D− / D+. Fixed in the chip (the OTG PHY's pads), so editing these moves nothing:
/// they're here so the pin checks keep everything else off them.
pub const PIN_USB_DM: u8 = 19;
pub const PIN_USB_DP: u8 = 20;

/// SWD clock in Hz until a host sets one with `DAP_SWJ_Clock`, and again once its
/// session ends; the background poll runs at it. Must be a speed SPI2 can make exactly
/// (see docs/swd-driver.md#clock-speed); the build checks. A target with a weak SWDIO
/// pull-up may need slower (see docs/hardware.md#swdio-and-the-pull-up).
pub const SWD_DEFAULT_FREQ_HZ: u32 = 2_000_000;
