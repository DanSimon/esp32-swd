//! Optional current-monitor task: samples an INA2xx current-sense chip over I²C,
//! hands each reading to the caller and renders it to an SSD1306 OLED display.
//! Either part may be missing or fail at any time; the task then keeps probing for it.
#![no_std]

pub use ina2xx_driver::Measurement;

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
use esp_hal::i2c::master::{
    BusTimeout, Config as I2cConfig, Error as I2cError, I2c, SoftwareTimeout,
};
use esp_hal::peripherals;
use esp_hal::time::{Duration, Rate};
use heapless::String;
use ssd1306::mode::BufferedGraphicsModeAsync;
use ssd1306::prelude::*;
use ssd1306::{I2CDisplayInterface, Ssd1306Async};

use ina2xx_driver::{Averaging, ConversionTime, Ina219, Ina226, Ina228, Mode};

/// The INA chip on the board.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Model {
    Ina219,
    Ina226,
    Ina228,
}

/// The board's monitor: its chip, shunt resistor and I²C address.
#[derive(Clone, Copy, Debug)]
pub struct Config {
    pub model: Model,
    /// The shunt resistor, in ohms (see docs/hardware.md#current-monitor).
    pub shunt_ohms: f32,
    /// The INA's 7-bit I²C address.
    pub addr: u8,
}

/// Full-scale current the INA219 and INA226 are calibrated for, in amps.
const MAX_AMPS: f32 = 4.0;

/// Pause between INA reads while it is answering (display or not).
const POLL_MS: u64 = 300;

/// First pause before probing again for whichever is missing or has just failed;
/// it doubles on each miss, up to `MAX_RETRY_MS`.
const RETRY_MS: u64 = 1000;

/// Longest pause between probes. An INA probe on a bus that doesn't answer blocks the
/// executor for up to `I2C_TIMEOUT_MS` (the display's accesses are async), so this
/// bounds what a board with nothing fitted loses, and how long a device that comes back
/// goes unseen.
const MAX_RETRY_MS: u64 = 2000;

/// Longest any one I²C transaction may take; must exceed the longest, a 17-byte display
/// write (about 2 ms at 100 kHz). Not the driver's default, which waits forever: a bus
/// held low would then hang the whole executor, USB included.
const I2C_TIMEOUT_MS: u64 = 20;

/// The I²C bus the INA and the display share, in async mode.
type Bus = Mutex<NoopRawMutex, I2c<'static, Async>>;

/// The display's async handle on the shared bus.
type DisplayDev<'a> = I2cDevice<'a, NoopRawMutex, I2c<'static, Async>>;

/// The SSD1306 OLED in buffered graphics mode, async so its flushes leave the executor
/// free for USB (see docs/architecture.md#current-monitor-and-usb).
type Display<'a> = Ssd1306Async<
    I2CInterface<DisplayDev<'a>>,
    DisplaySize128x32,
    BufferedGraphicsModeAsync<DisplaySize128x32>,
>;

/// Blocking access to the shared bus, for the INA driver, whose reads are a few bytes
/// each. The display and the INA are used in turn from one task, so the bus is always
/// free when the INA asks.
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

/// Peripherals `run()` owns: I2C0 and its two pads, which may be any GPIOs.
pub struct Peripherals {
    pub i2c0: peripherals::I2C0<'static>,
    /// I²C clock line.
    pub scl: AnyPin<'static>,
    /// I²C data line.
    pub sda: AnyPin<'static>,
}

/// The driver for the board's INA chip.
enum Ina<'a> {
    Ina219(Ina219<BlockingDevice<'a>>),
    Ina226(Ina226<BlockingDevice<'a>>),
    Ina228(Ina228<BlockingDevice<'a>>),
}

impl Ina<'_> {
    /// Takes a reading; `None` if the chip didn't answer.
    fn read(&mut self) -> Option<Measurement> {
        match self {
            Ina::Ina219(d) => d.read().ok(),
            Ina::Ina226(d) => d.read().ok(),
            Ina::Ina228(d) => d.read().ok(),
        }
    }

    /// The INA228's active auto-range (`LO`/`HI`), which sets the reading's resolution;
    /// `None` for the other chips.
    fn range_label(&self) -> Option<&'static str> {
        match self {
            Ina::Ina228(d) => Some(d.range().label()),
            _ => None,
        }
    }
}

/// Probes for the INA chip `config` names and configures it; `None` if it doesn't answer.
fn new_ina(bus: &Bus, config: Config) -> Option<Ina<'_>> {
    let dev = BlockingDevice(bus);
    let (addr, shunt) = (config.addr, config.shunt_ohms);
    // The INA228 derives its Current_LSB from the (auto-)selected range, so it takes no
    // full-scale current; the INA219/INA226 take one.
    match config.model {
        Model::Ina219 => Ina219::new(dev, addr, shunt, MAX_AMPS)
            .ok()
            .map(Ina::Ina219),
        Model::Ina226 => Ina226::new(dev, addr, shunt, MAX_AMPS)
            .ok()
            .map(Ina::Ina226),
        Model::Ina228 => Ina228::new(
            dev,
            addr,
            shunt,
            ina2xx_driver::RangeMode::Auto,
            ina2xx_driver::AdcConfig {
                mode: Mode::Continuous(true, true, true),
                bus_conversion_time: ConversionTime::_280us,
                shunt_conversion_time: ConversionTime::_280us,
                temp_conversion_time: ConversionTime::_280us,
                averaging: Averaging::_128,
            },
        )
        .ok()
        .map(Ina::Ina228),
    }
}

/// Brings up the display; `None` if it doesn't answer.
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

/// Runs the monitor forever, passing every result to `sink`: `Some` after a good
/// reading, `None` while the INA is missing or when a read fails. A missing or failing
/// INA or display isn't an error: it is probed for again, backing off from `RETRY_MS`
/// to `MAX_RETRY_MS`. Every transaction has a timeout, so the rest of the firmware never
/// depends on this hardware being fitted or the bus being sane.
pub async fn run(p: Peripherals, config: Config, mut sink: impl FnMut(Option<Measurement>)) -> ! {
    let i2c_config = I2cConfig::default()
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
                ina = new_ina(&bus, config);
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
                Some(m) => {
                    match dev.range_label() {
                        Some(range) => write!(buf, "{range} {:.3} mA", m.current_ma),
                        None => write!(buf, "{:.3} mA", m.current_ma),
                    }
                    .ok();
                    reading = Some(m);
                }
                None => ina = None,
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
