//! Pin assignments and the SWD clock. Every build takes its SWD pins from `PORTS`, so
//! editing a row (or another pin constant here) is all a remap needs; the build checks
//! the result (`pins.rs`) and refuses a pin that doesn't exist or is already taken.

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

/// The port table of a single-port build: one row, the default wiring (see the README).
/// SWDIO is driven on 5 and read back on 3, both wired to the target's SWDIO pin.
#[cfg(not(feature = "multiport"))]
#[rustfmt::skip]
pub const PORTS: [Port; 1] = [
    Port { swclk: 6, swdio: 5, swdio_sense: 3, nreset: Some(7), enable: None },
];

/// The port table, the same default for both multiport modes, so one wiring serves
/// either build. Each board has its own SWDIO (doubling as sense) and its own SWCLK,
/// with no nRESET and no enables. A port off the wire has its SWCLK held low, so its
/// board sees no clock edges.
///
/// Lines mode also accepts a table that shares SWCLK or nRESET between ports;
/// `multiprobe` doesn't, since every port's session stays live while another has the
/// wire. These pins take GPIOs 8 and 9 (the current monitor's I²C), so this table
/// builds only without an INA chip.
#[cfg(feature = "multiport")]
#[rustfmt::skip]
pub const PORTS: [Port; 4] = [
    Port { swclk: 2,  swdio: 3,  swdio_sense: 3,  nreset: None, enable: None },
    Port { swclk: 1,  swdio: 5,  swdio_sense: 5,  nreset: None, enable: None },
    Port { swclk: 8,  swdio: 9,  swdio_sense: 9,  nreset: None, enable: None },
    Port { swclk: 10, swdio: 11, swdio_sense: 11, nreset: None, enable: None },
];

/// Number of target ports: 1 unless a multiport mode is on.
pub const PORT_COUNT: usize = PORTS.len();

/// Data pin of the onboard WS2812 status LED (`neopixel` feature). 48, as on the
/// ESP32-S3-DevKitC-1 v1.0; other boards differ (the DevKitC-1 v1.1 uses 38).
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
/// session ends. The background poll runs at it between host sessions. Must be a speed
/// SPI2 can make exactly (80 MHz divided by `pre × n`, `pre` 1–16, `n` 2–64); the build
/// checks.
pub const SWD_DEFAULT_FREQ_HZ: u32 = 2_000_000;

/// The fastest SWD clock a host can ask for: a faster `DAP_SWJ_Clock` request gets this.
/// Must be a speed SPI2 can make exactly, as `SWD_DEFAULT_FREQ_HZ` must. 11.43 MHz
/// (80 MHz / 7) is the fastest the hardware tests' clock sweep saw a board pass at; the
/// next speed up, 13.33 MHz, failed on every board (see `docs/swd-driver.md`).
///
/// A target's own limit is usually lower, and set by the SWDIO rise time, not the
/// ESP32: the pad is open-drain, so a host-driven `1` is high-Z and the line is pulled
/// up by the target (~13 kΩ on an nRF52840) against the cable capacitance. A target
/// with a weaker pull-up (~50-80 kΩ, e.g. RP2040) needs a slower clock from its host,
/// or an external pull-up on SWDIO.
pub const SWD_MAX_FREQ_HZ: u32 = 11_428_571;
