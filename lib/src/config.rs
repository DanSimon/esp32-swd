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
    /// Board enable, if the board has one. Driven high while the port is in use: lines
    /// mode drives it only while the port is selected, every other build from boot.
    pub enable: Option<u8>,
}

/// The port table of a single-port build: one row, the default wiring (see
/// docs/hardware.md#pins).
#[cfg(not(feature = "multiport"))]
#[rustfmt::skip]
pub const PORTS: [Port; 1] = [
    Port { swclk: 6, swdio: 5, swdio_sense: 3, nreset: Some(7), enable: None },
];

/// The port table of both multiport modes, so one wiring serves either build. It uses
/// GPIO 8 and 9, the current monitor's I²C, so it builds only without an INA chip. Each
/// mode's rules for the table are in docs/multiport.md#the-port-table.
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

/// Data pin of the onboard WS2812 status LED (`neopixel` feature). It differs between
/// boards: see docs/hardware.md#status-led.
pub const PIN_NEOPIXEL: u8 = 48;
/// Data pin of the per-port status LED strip (`multiport` with `neopixel`): a chain
/// of `PORT_COUNT` WS2812s, LED *n* showing port *n*, nearest the probe first. `None`
/// builds the probe without one.
#[cfg(feature = "multiport")]
pub const PIN_PORT_LEDS: Option<u8> = Some(12);
/// Momentary switch to GND (internal pull-up) that cycles to the next port (lines mode).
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
