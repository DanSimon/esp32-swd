//! Optional current-monitor task: samples an INA2xx current-sense chip over I²C,
//! hands each reading to the caller and renders it to an SSD1306 OLED display.
//! Either part may be missing or fail at any time; the task then keeps probing for it.
#![no_std]

pub mod ina2xx;

pub use ina2xx::Measurement;

use core::fmt::Write;

use embassy_embedded_hal::shared_bus::asynch::i2c::I2cDevice;
use embassy_sync::blocking_mutex::raw::NoopRawMutex;
use embassy_sync::mutex::Mutex;
use embassy_time::{Duration as EmbassyDuration, Instant, Timer};
use embedded_graphics::mono_font::MonoTextStyle;
use embedded_graphics::mono_font::ascii::FONT_10X20;
use embedded_graphics::pixelcolor::BinaryColor;
use embedded_graphics::prelude::*;
use embedded_graphics::text::Text;
use esp_hal::Async;
use esp_hal::gpio::AnyPin;
use esp_hal::i2c::master::{BusTimeout, Config, Error as I2cError, I2c, SoftwareTimeout};
use esp_hal::peripherals;
use esp_hal::time::{Duration, Rate};
use heapless::String;
use ssd1306::mode::BufferedGraphicsModeAsync;
use ssd1306::prelude::*;
use ssd1306::{I2CDisplayInterface, Ssd1306Async};

// ---------------------------------------------------------------------------
// Compile-time chip selection
//
// Exactly one of the `ina219` / `ina226` / `ina228` features must be enabled.
// `Ina` aliases the selected driver; all three share the same
// `new(i2c, addr, r_shunt_ohms, max_amps)` constructor and `read()` API.
// ---------------------------------------------------------------------------

#[cfg(not(any(feature = "ina219", feature = "ina226", feature = "ina228")))]
compile_error!("enable exactly one INA chip feature: `ina219`, `ina226`, or `ina228`");

#[cfg(any(
    all(feature = "ina219", feature = "ina226"),
    all(feature = "ina219", feature = "ina228"),
    all(feature = "ina226", feature = "ina228"),
))]
compile_error!("enable only one INA chip feature: `ina219`, `ina226`, or `ina228`");

#[cfg(feature = "ina219")]
use ina2xx::Ina219 as Ina;
#[cfg(feature = "ina226")]
use ina2xx::Ina226 as Ina;
#[cfg(feature = "ina228")]
use ina2xx::Ina228 as Ina;

#[cfg(feature = "ina228")]
use self::ina2xx::{Averaging, ConversionTime, Mode};

/// Shunt resistor value in ohms, a build-time constant: set it to your board's shunt
/// (0.1 Ω on the example board in `docs/hardware.md`).
const SHUNT_OHMS: f32 = 0.1;

/// Pause between INA reads while it is answering (display or not).
const POLL_MS: u64 = 300;

/// First pause before probing again for whichever is missing or has just failed;
/// it doubles on each miss, up to `MAX_RETRY_MS`.
const RETRY_MS: u64 = 1000;

/// Longest pause between probes. A bus that doesn't answer can stall the
/// executor for up to one `I2C_TIMEOUT_MS` per probe (the INA's accesses are
/// blocking; the display's are not), so a board with nothing fitted, or
/// something else on these pins, loses at most ~20 ms every 2 s; a device that
/// comes back is found within 2 s.
const MAX_RETRY_MS: u64 = 2000;

/// Longest any one I²C transaction may take. The driver's default is to wait
/// forever, and a bus held low (by something else on the pins, or a wedged
/// device) then hangs the whole executor, USB included. The longest transaction
/// here is a 17-byte display write, about 2 ms at 100 kHz.
const I2C_TIMEOUT_MS: u64 = 20;

/// The I²C bus the INA and the display share, in async mode.
type Bus = Mutex<NoopRawMutex, I2c<'static, Async>>;

/// The display's async handle on the shared bus.
type DisplayDev<'a> = I2cDevice<'a, NoopRawMutex, I2c<'static, Async>>;

/// The SSD1306 OLED in buffered graphics mode, driven asynchronously so its flushes
/// leave the executor free for USB.
type Display<'a> = Ssd1306Async<
    I2CInterface<DisplayDev<'a>>,
    DisplaySize128x32,
    BufferedGraphicsModeAsync<DisplaySize128x32>,
>;

/// Blocking access to the shared bus, for the INA driver. Its reads are a few
/// bytes each, so blocking the executor for them is harmless; the display's
/// flushes (a whole frame) go through the async `I2cDevice` instead. Both are
/// used in turn from the one task, so the bus is always free when the INA asks.
struct BlockingDevice<'a>(&'a Bus);

impl embedded_hal::i2c::ErrorType for BlockingDevice<'_> {
    type Error = I2cError;
}

impl embedded_hal::i2c::I2c for BlockingDevice<'_> {
    fn transaction(
        &mut self,
        address: u8,
        operations: &mut [embedded_hal::i2c::Operation<'_>],
    ) -> Result<(), Self::Error> {
        let mut bus = self
            .0
            .try_lock()
            .expect("the display holds the I2C bus only while it is awaited");
        embedded_hal::i2c::I2c::transaction(&mut *bus, address, operations)
    }
}

/// Peripherals handed to `run()`: I2C0 and its two pads, any GPIOs.
pub struct Peripherals {
    pub i2c0: peripherals::I2C0<'static>,
    /// I2C clock line
    pub scl: AnyPin<'static>,
    /// I2C data line
    pub sda: AnyPin<'static>,
}

/// Probe for the INA chip and configure it; `None` if it doesn't answer.
fn new_ina(bus: &Bus) -> Option<Ina<BlockingDevice<'_>>> {
    // The INA228 derives its Current_LSB from the (auto-)selected range, so it
    // takes no `max_amps`; the INA219/INA226 take an explicit full-scale current.
    #[cfg(feature = "ina228")]
    let ina = Ina::new(
        BlockingDevice(bus),
        ina2xx::DEFAULT_ADDR,
        SHUNT_OHMS,
        ina2xx::RangeMode::Auto,
        ina2xx::AdcConfig {
            mode: Mode::Continuous(true, true, true),
            bus_conversion_time: ConversionTime::_280us,
            shunt_conversion_time: ConversionTime::_280us,
            temp_conversion_time: ConversionTime::_280us,
            averaging: Averaging::_128,
        },
    );
    #[cfg(not(feature = "ina228"))]
    let ina = Ina::new(BlockingDevice(bus), ina2xx::DEFAULT_ADDR, SHUNT_OHMS, 4.0);
    ina.ok()
}

/// Bring up the display; `None` if it doesn't answer.
async fn new_display(bus: &Bus) -> Option<Display<'_>> {
    let mut display = Ssd1306Async::new(
        I2CDisplayInterface::new(I2cDevice::new(bus)),
        DisplaySize128x32,
        DisplayRotation::Rotate0,
    )
    .into_buffered_graphics_mode();
    display.init().await.ok()?;
    Some(display)
}

/// Run the monitor forever, passing every result to `sink`: `Some` after a good
/// reading, `None` while the INA is missing or when a read fails. The INA is read
/// every `POLL_MS` whenever it answers, display or not. A missing INA or display is
/// not an error: each is probed again, backing off from `RETRY_MS` to
/// `MAX_RETRY_MS`, until it answers, and one that stops answering (an I²C glitch, a
/// loose connector) is dropped and probed for again. Every transaction has a
/// timeout, so the rest of the firmware never depends on this hardware being fitted
/// or on the bus being sane.
pub async fn run(p: Peripherals, mut sink: impl FnMut(Option<Measurement>)) -> ! {
    let i2c_config = Config::default()
        .with_frequency(Rate::from_khz(100))
        .with_timeout(BusTimeout::Maximum)
        .with_software_timeout(SoftwareTimeout::Transaction(Duration::from_millis(
            I2C_TIMEOUT_MS,
        )));
    let Ok(i2c) = I2c::new(p.i2c0, i2c_config) else {
        loop {
            sink(None);
            Timer::after_secs(3600).await;
        }
    };
    let bus: Bus = Mutex::new(i2c.with_sda(p.sda).with_scl(p.scl).into_async());

    let mut ina = None;
    let mut display = None;
    let text_style = MonoTextStyle::new(&FONT_10X20, BinaryColor::On);
    let mut retry_ms = RETRY_MS;
    // When to probe for whichever of the two is missing.
    let mut next_probe = Instant::now();

    loop {
        let missing = ina.is_none() || display.is_none();
        let probed = missing && Instant::now() >= next_probe;
        if probed {
            if ina.is_none() {
                ina = new_ina(&bus);
            }
            if display.is_none() {
                display = new_display(&bus).await;
            }
        }
        let had_both = !missing;

        let mut buf: String<32> = String::new();
        let mut reading = None;
        if let Some(dev) = ina.as_mut() {
            match dev.read() {
                Ok(m) => {
                    // On the INA228 prefix the active auto-range (LO/HI) so it is
                    // clear which resolution the reading was taken at.
                    #[cfg(feature = "ina228")]
                    write!(buf, "{} {:.3} mA", dev.range().label(), m.current_ma).ok();
                    #[cfg(not(feature = "ina228"))]
                    write!(buf, "{:.3} mA", m.current_ma).ok();
                    reading = Some(m);
                }
                Err(_) => ina = None,
            }
        }
        sink(reading);
        if ina.is_none() {
            buf.clear();
            buf.push_str("no INA").ok();
        }

        if let Some(d) = display.as_mut() {
            d.clear_buffer();
            Text::new(&buf, Point::new(0, 24), text_style).draw(d).ok();
            if d.flush().await.is_err() {
                display = None;
            }
        }

        let now = Instant::now();
        if ina.is_some() && display.is_some() {
            retry_ms = RETRY_MS;
        } else if had_both || probed {
            // Just dropped one, or just probed and still missing one.
            next_probe = now + EmbassyDuration::from_millis(retry_ms);
            retry_ms = (retry_ms * 2).min(MAX_RETRY_MS);
        }
        if ina.is_some() {
            Timer::after_millis(POLL_MS).await;
        } else {
            Timer::at(next_probe).await;
        }
    }
}
