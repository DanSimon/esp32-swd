//! Register-level driver for the INA219/226/228 I²C current-sense chips:
//! configuration and reads of bus voltage, shunt voltage, current, and power.

use embedded_hal::i2c::I2c;

// ---------------------------------------------------------------------------
// Register addresses (shared layout for INA219 and INA226)
// ---------------------------------------------------------------------------

const REG_CONFIG: u8 = 0x00;
const REG_SHUNT_VOLTAGE: u8 = 0x01;
const REG_BUS_VOLTAGE: u8 = 0x02;
const REG_POWER: u8 = 0x03;
const REG_CURRENT: u8 = 0x04;
const REG_CALIBRATION: u8 = 0x05;

// INA226-only
const INA226_REG_DIE_ID: u8 = 0xFF;
const INA226_EXPECTED_DIE_ID: u16 = 0x2260;

// ---------------------------------------------------------------------------
// INA228 register map (distinct from the INA219/INA226 layout above)
//
// The INA228 is a 20-bit power monitor with a different register set and wider
// (24-bit) conversion-result registers.
// ---------------------------------------------------------------------------

const INA228_REG_CONFIG: u8 = 0x00;
const INA228_REG_ADC_CONFIG: u8 = 0x01;
const INA228_REG_SHUNT_CAL: u8 = 0x02;
const INA228_REG_VBUS: u8 = 0x05;
const INA228_REG_CURRENT: u8 = 0x07;
const INA228_REG_POWER: u8 = 0x08;
const INA228_REG_DEVICE_ID: u8 = 0x3F;
/// DEVICE_ID register holds the 12-bit device id in bits `[15:4]`; for the INA228
/// this is 0x228 (the low nibble is the silicon revision and is masked off).
const INA228_EXPECTED_DEVICE_ID: u16 = 0x228;

// ---------------------------------------------------------------------------
// Public types
// ---------------------------------------------------------------------------

pub const DEFAULT_ADDR: u8 = 0x40;

#[derive(Debug, Clone, Copy)]
pub struct Measurement {
    /// Bus voltage in millivolts.
    pub bus_voltage_mv: f32,
    /// Load current in milliamps (positive = current flowing into V+).
    pub current_ma: f32,
    /// Power in milliwatts.
    pub power_mw: f32,
}

#[derive(Debug)]
pub enum Error<E> {
    I2c(E),
    /// Chip ID mismatch — wrong device or address.
    NotFound,
    /// The calibration value, `k / (max_amps / 32768 × r_shunt_ohms)` for the chip's
    /// constant `k`, doesn't fit its register. The smaller the shunt, the larger
    /// `max_amps` has to be: increase it.
    InvalidCalibration,
}

// ---------------------------------------------------------------------------
// INA219
// ---------------------------------------------------------------------------

pub struct Ina219<I2C> {
    i2c: I2C,
    addr: u8,
    current_lsb_ma: f32,
    power_lsb_mw: f32,
}

impl<I2C: I2c> Ina219<I2C> {
    /// Initialize the INA219 for continuous shunt+bus measurement.
    ///
    /// `r_shunt_ohms` — shunt resistor value (e.g. 0.1 for 100 mΩ)
    /// `max_amps`     — maximum expected current; determines Current_LSB precision
    pub fn new(
        i2c: I2C,
        addr: u8,
        r_shunt_ohms: f32,
        max_amps: f32,
    ) -> Result<Self, Error<I2C::Error>> {
        let current_lsb_a = max_amps / 32768.0;
        // Cal = trunc(0.04096 / (Current_LSB * R_shunt))
        let cal_f = 0.04096 / (current_lsb_a * r_shunt_ohms);
        if cal_f > u16::MAX as f32 {
            return Err(Error::InvalidCalibration);
        }
        let cal = cal_f as u16;

        let mut dev = Self {
            i2c,
            addr,
            current_lsb_ma: current_lsb_a * 1000.0,
            power_lsb_mw: current_lsb_a * 20_000.0, // 20 * Current_LSB, converted to mW
        };

        // Software reset, then configure:
        // BRNG=32V, PGA=±320mV, BADC=12-bit (532µs), SADC=12-bit (532µs),
        // MODE=continuous shunt+bus.
        dev.write_reg(REG_CONFIG, 0x8000)?;
        dev.write_reg(REG_CONFIG, 0x3B9F)?;
        dev.write_reg(REG_CALIBRATION, cal)?;

        Ok(dev)
    }

    pub fn read(&mut self) -> Result<Measurement, Error<I2C::Error>> {
        let bus_raw = self.read_reg(REG_BUS_VOLTAGE)?;
        let current_raw = self.read_reg(REG_CURRENT)? as i16;
        let power_raw = self.read_reg(REG_POWER)?;

        // Bus voltage: bits [15:3], LSB = 4 mV.
        let bus_voltage_mv = ((bus_raw >> 3) as f32) * 4.0;
        let current_ma = (current_raw as f32) * self.current_lsb_ma;
        let power_mw = (power_raw as f32) * self.power_lsb_mw;

        Ok(Measurement {
            bus_voltage_mv,
            current_ma,
            power_mw,
        })
    }

    fn read_reg(&mut self, reg: u8) -> Result<u16, Error<I2C::Error>> {
        let mut buf = [0u8; 2];
        self.i2c
            .write_read(self.addr, &[reg], &mut buf)
            .map_err(Error::I2c)?;
        Ok(u16::from_be_bytes(buf))
    }

    fn write_reg(&mut self, reg: u8, val: u16) -> Result<(), Error<I2C::Error>> {
        let b = val.to_be_bytes();
        self.i2c
            .write(self.addr, &[reg, b[0], b[1]])
            .map_err(Error::I2c)
    }
}

// ---------------------------------------------------------------------------
// INA226
// ---------------------------------------------------------------------------

pub struct Ina226<I2C> {
    i2c: I2C,
    addr: u8,
    current_lsb_ma: f32,
    power_lsb_mw: f32,
}

impl<I2C: I2c> Ina226<I2C> {
    /// Initialize the INA226 for continuous shunt+bus measurement.
    ///
    /// Configured with 16-sample averaging and 1.1 ms conversion times,
    /// giving a ~35 ms total cycle time (~28 Hz effective sample rate).
    ///
    /// `r_shunt_ohms` — shunt resistor value (e.g. 0.1 for 100 mΩ)
    /// `max_amps`     — maximum expected current; determines Current_LSB precision
    pub fn new(
        i2c: I2C,
        addr: u8,
        r_shunt_ohms: f32,
        max_amps: f32,
    ) -> Result<Self, Error<I2C::Error>> {
        let current_lsb_a = max_amps / 32768.0;
        // Cal = 0.00512 / (Current_LSB * R_shunt)
        let cal_f = 0.00512 / (current_lsb_a * r_shunt_ohms);
        // Calibration register is 15-bit (bit 15 is reserved and always reads 0).
        if cal_f > 0x7FFF_u16 as f32 {
            return Err(Error::InvalidCalibration);
        }
        let cal = cal_f as u16;

        let mut dev = Self {
            i2c,
            addr,
            current_lsb_ma: current_lsb_a * 1000.0,
            power_lsb_mw: current_lsb_a * 25_000.0, // 25 * Current_LSB, converted to mW
        };

        let die_id = dev.read_reg(INA226_REG_DIE_ID)?;
        if die_id != INA226_EXPECTED_DIE_ID {
            return Err(Error::NotFound);
        }

        // Software reset, then configure:
        // AVG=16 samples [11:9]=010, VBUSCT=1.1ms [8:6]=100,
        // VSHCT=1.1ms [5:3]=100, MODE=continuous shunt+bus [2:0]=111.
        dev.write_reg(REG_CONFIG, 0x8000)?;
        dev.write_reg(REG_CONFIG, 0x0527)?;
        dev.write_reg(REG_CALIBRATION, cal)?;

        Ok(dev)
    }

    /// Returns raw register values useful for verifying calibration and shunt measurement.
    ///
    /// Fields: (config, calibration, shunt_voltage_raw [2.5 µV/LSB], current_raw)
    pub fn read_diagnostics(&mut self) -> Result<(u16, u16, i16, i16), Error<I2C::Error>> {
        let config = self.read_reg(REG_CONFIG)?;
        let calibration = self.read_reg(REG_CALIBRATION)?;
        let shunt_voltage_raw = self.read_reg(REG_SHUNT_VOLTAGE)? as i16;
        let current_raw = self.read_reg(REG_CURRENT)? as i16;
        Ok((config, calibration, shunt_voltage_raw, current_raw))
    }

    pub fn read(&mut self) -> Result<Measurement, Error<I2C::Error>> {
        let bus_raw = self.read_reg(REG_BUS_VOLTAGE)? as i16;
        let current_raw = self.read_reg(REG_CURRENT)? as i16;
        let power_raw = self.read_reg(REG_POWER)?;

        // Bus voltage LSB = 1.25 mV.
        let bus_voltage_mv = (bus_raw as f32) * 1.25;
        let current_ma = (current_raw as f32) * self.current_lsb_ma;
        let power_mw = (power_raw as f32) * self.power_lsb_mw;

        Ok(Measurement {
            bus_voltage_mv,
            current_ma,
            power_mw,
        })
    }

    fn read_reg(&mut self, reg: u8) -> Result<u16, Error<I2C::Error>> {
        let mut buf = [0u8; 2];
        self.i2c
            .write_read(self.addr, &[reg], &mut buf)
            .map_err(Error::I2c)?;
        Ok(u16::from_be_bytes(buf))
    }

    fn write_reg(&mut self, reg: u8, val: u16) -> Result<(), Error<I2C::Error>> {
        let b = val.to_be_bytes();
        self.i2c
            .write(self.addr, &[reg, b[0], b[1]])
            .map_err(Error::I2c)
    }
}

// ---------------------------------------------------------------------------
// INA228
// ---------------------------------------------------------------------------

/// INA228 ADCRANGE selection — the chip's two analog full-scale shunt ranges.
///
/// The shunt full-scale voltage sets the maximum measurable current
/// (`full_scale_v / R_shunt`). The lower range has 4× finer shunt-ADC
/// resolution, so it is preferred for low-current sensing; the higher range
/// trades resolution for ~4× more current headroom.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Ina228Range {
    /// ADCRANGE=1: ±40.96 mV shunt full-scale. Highest resolution, lower current ceiling.
    Low,
    /// ADCRANGE=0: ±163.84 mV shunt full-scale. Coarser, higher current ceiling.
    High,
}

impl Ina228Range {
    /// Shunt full-scale voltage in volts for this range.
    fn full_scale_v(self) -> f32 {
        match self {
            Ina228Range::Low => 0.040_96,
            Ina228Range::High => 0.163_84,
        }
    }

    /// CONFIG-register bit pattern selecting this range (ADCRANGE is bit 4).
    fn config_bits(self) -> u16 {
        match self {
            Ina228Range::Low => 1 << 4,
            Ina228Range::High => 0,
        }
    }

    /// SHUNT_CAL multiplier — the datasheet requires ×4 when ADCRANGE=1.
    fn cal_mult(self) -> f32 {
        match self {
            Ina228Range::Low => 4.0,
            Ina228Range::High => 1.0,
        }
    }

    /// Short two-character label for status displays.
    pub fn label(self) -> &'static str {
        match self {
            Ina228Range::Low => "LO",
            Ina228Range::High => "HI",
        }
    }
}

/// How the analog shunt range is chosen: either auto-ranged by the driver or
/// pinned to a fixed [`Ina228Range`].
///
/// In [`RangeMode::Auto`] the driver starts at the finest range and switches as
/// the measured current rises/falls (see [`Ina228::read`]); the user need not
/// pick a starting range. In [`RangeMode::Fixed`] the chip stays on the given
/// range.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RangeMode {
    /// Driver-managed range switching with hysteresis.
    Auto,
    /// Pinned to a single range.
    Fixed(Ina228Range),
}

impl RangeMode {
    /// Resolve to the `(starting range, auto-range enabled)` pair the driver
    /// tracks internally. Auto-ranging begins on the finest ([`Ina228Range::Low`]) range.
    fn resolve(self) -> (Ina228Range, bool) {
        match self {
            RangeMode::Auto => (Ina228Range::Low, true),
            RangeMode::Fixed(range) => (range, false),
        }
    }
}

/// Per-channel ADC conversion time, used for the bus, shunt, and temperature
/// VxCT fields of the INA228 ADC_CONFIG register. Longer times reduce noise at
/// the cost of throughput.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[allow(non_camel_case_types)]
pub enum ConversionTime {
    _50us,
    _84us,
    _150us,
    _280us,
    _540us,
    _1052us,
    _2074us,
    _4120us,
}

impl ConversionTime {
    /// 3-bit field encoding (0–7) as defined by the datasheet VxCT table.
    fn bits(self) -> u16 {
        match self {
            ConversionTime::_50us => 0,
            ConversionTime::_84us => 1,
            ConversionTime::_150us => 2,
            ConversionTime::_280us => 3,
            ConversionTime::_540us => 4,
            ConversionTime::_1052us => 5,
            ConversionTime::_2074us => 6,
            ConversionTime::_4120us => 7,
        }
    }
}

/// ADC sample-averaging count (AVG field of ADC_CONFIG). The chip accumulates
/// this many conversions per reported result; higher counts lower noise but
/// raise the effective conversion period proportionally.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[allow(non_camel_case_types)]
pub enum Averaging {
    _1,
    _4,
    _16,
    _64,
    _128,
    _256,
    _512,
    _1024,
}

impl Averaging {
    /// 3-bit field encoding (0–7) as defined by the datasheet AVG table.
    fn bits(self) -> u16 {
        match self {
            Averaging::_1 => 0,
            Averaging::_4 => 1,
            Averaging::_16 => 2,
            Averaging::_64 => 3,
            Averaging::_128 => 4,
            Averaging::_256 => 5,
            Averaging::_512 => 6,
            Averaging::_1024 => 7,
        }
    }
}

/// ADC operating mode (MODE field of ADC_CONFIG). The three booleans select
/// which channels are converted, in the order `(bus, shunt, temperature)`.
///
/// Note that [`Ina228::read`] reports bus voltage, current (from the shunt),
/// and power, so disabling the bus or shunt channel leaves those readings
/// stale. In [`Mode::Triggered`] each conversion runs once per
/// [`Ina228::trigger`] (or per write of the config); in [`Mode::Continuous`]
/// the chip free-runs.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    /// Powered down — no conversions, lowest quiescent current.
    Shutdown,
    /// Single-shot conversion of the selected `(bus, shunt, temperature)` channels.
    Triggered(bool, bool, bool),
    /// Free-running conversion of the selected `(bus, shunt, temperature)` channels.
    Continuous(bool, bool, bool),
}

impl Mode {
    /// 4-bit MODE field: bit 3 = continuous, bit 2 = temperature, bit 1 = shunt,
    /// bit 0 = bus (matching the datasheet MODE table).
    fn bits(self) -> u16 {
        let channels = |bus: bool, shunt: bool, temp: bool| -> u16 {
            (bus as u16) | ((shunt as u16) << 1) | ((temp as u16) << 2)
        };
        match self {
            Mode::Shutdown => 0x0,
            Mode::Triggered(bus, shunt, temp) => channels(bus, shunt, temp),
            Mode::Continuous(bus, shunt, temp) => 0b1000 | channels(bus, shunt, temp),
        }
    }
}

/// User-settable contents of the INA228 ADC_CONFIG register: operating mode,
/// the three per-channel conversion times, and the averaging count.
///
/// [`AdcConfig::default`] is continuous bus+shunt+temperature, 540 µs on every
/// channel, 16-sample averaging.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AdcConfig {
    pub mode: Mode,
    pub bus_conversion_time: ConversionTime,
    pub shunt_conversion_time: ConversionTime,
    pub temp_conversion_time: ConversionTime,
    pub averaging: Averaging,
}

impl Default for AdcConfig {
    fn default() -> Self {
        Self {
            mode: Mode::Continuous(true, true, true),
            bus_conversion_time: ConversionTime::_540us,
            shunt_conversion_time: ConversionTime::_540us,
            temp_conversion_time: ConversionTime::_540us,
            averaging: Averaging::_16,
        }
    }
}

impl AdcConfig {
    /// Packs the fields into the 16-bit ADC_CONFIG register value:
    /// `MODE[15:12]`, `VBUSCT[11:9]`, `VSHCT[8:6]`, `VTCT[5:3]`, `AVG[2:0]`.
    fn to_register_bits(self) -> u16 {
        (self.mode.bits() << 12)
            | (self.bus_conversion_time.bits() << 9)
            | (self.shunt_conversion_time.bits() << 6)
            | (self.temp_conversion_time.bits() << 3)
            | self.averaging.bits()
    }
}

/// Driver for the TI INA228 20-bit I2C power/energy monitor.
///
/// Current and bus voltage are derived from the 20-bit conversion registers
/// using the datasheet scaling: `Current = CURRENT_LSB * value`, `Power = 3.2 *
/// CURRENT_LSB * value`, and VBUS LSB = 195.3125 µV. The analog full-scale
/// shunt range ([`Ina228Range`]) is selectable, and `Current_LSB` is always
/// derived from the active range + shunt for maximum resolution. When
/// auto-ranging is enabled, [`Ina228::read`] switches range as current
/// rises/falls (with hysteresis) so low currents are read at the finest LSB.
pub struct Ina228<I2C> {
    i2c: I2C,
    addr: u8,
    r_shunt_ohms: f32,
    range: Ina228Range,
    auto_range: bool,
    adc_config: AdcConfig,
    current_lsb_ma: f32,
    power_lsb_mw: f32,
}

impl<I2C: I2c> Ina228<I2C> {
    /// Initialize the INA228.
    ///
    /// `r_shunt_ohms` — shunt resistor value (e.g. 0.1 for 100 mΩ)
    /// `range_mode`   — auto-range, or pin to a fixed [`Ina228Range`]
    /// `adc_config`   — ADC mode, conversion times, and averaging
    ///   ([`AdcConfig::default`] matches the chip's typical continuous setup)
    pub fn new(
        i2c: I2C,
        addr: u8,
        r_shunt_ohms: f32,
        range_mode: RangeMode,
        adc_config: AdcConfig,
    ) -> Result<Self, Error<I2C::Error>> {
        let (range, auto_range) = range_mode.resolve();
        let mut dev = Self {
            i2c,
            addr,
            r_shunt_ohms,
            range,
            auto_range,
            adc_config,
            current_lsb_ma: 0.0,
            power_lsb_mw: 0.0,
        };

        let device_id = dev.read_reg16(INA228_REG_DEVICE_ID)? >> 4;
        if device_id != INA228_EXPECTED_DEVICE_ID {
            return Err(Error::NotFound);
        }

        // Software reset (CONFIG bit 15 = RST).
        dev.write_reg16(INA228_REG_CONFIG, 0x8000)?;
        dev.write_reg16(INA228_REG_ADC_CONFIG, adc_config.to_register_bits())?;
        // Applies the ADCRANGE bit, SHUNT_CAL, and Current_LSB for `range`.
        dev.apply_range(range)?;

        Ok(dev)
    }

    /// The ADC configuration currently programmed into the chip.
    pub fn adc_config(&self) -> AdcConfig {
        self.adc_config
    }

    /// Reprogram the ADC_CONFIG register (mode, conversion times, averaging).
    ///
    /// In a triggered mode this write also kicks off a fresh conversion.
    pub fn set_adc_config(&mut self, adc_config: AdcConfig) -> Result<(), Error<I2C::Error>> {
        self.write_reg16(INA228_REG_ADC_CONFIG, adc_config.to_register_bits())?;
        self.adc_config = adc_config;
        Ok(())
    }

    /// Re-trigger a single-shot conversion in [`Mode::Triggered`] by rewriting the
    /// current ADC_CONFIG. Has no useful effect in continuous mode.
    pub fn trigger(&mut self) -> Result<(), Error<I2C::Error>> {
        self.write_reg16(INA228_REG_ADC_CONFIG, self.adc_config.to_register_bits())
    }

    /// The range currently in effect (useful for display when auto-ranging).
    pub fn range(&self) -> Ina228Range {
        self.range
    }

    /// Enable or disable automatic range switching during [`Ina228::read`].
    pub fn set_auto_range(&mut self, auto_range: bool) {
        self.auto_range = auto_range;
    }

    /// Force a specific range (disables nothing; just reconfigures the chip now).
    pub fn set_range(&mut self, range: Ina228Range) -> Result<(), Error<I2C::Error>> {
        self.apply_range(range)
    }

    /// Programs CONFIG (ADCRANGE) and SHUNT_CAL for `range` and recomputes the
    /// scaling factors so that the 20-bit register spans the range's full-scale
    /// current at the finest possible `Current_LSB`.
    fn apply_range(&mut self, range: Ina228Range) -> Result<(), Error<I2C::Error>> {
        // Match Current_LSB to the range full-scale for maximum resolution:
        // Current_LSB = (full_scale_v / R_shunt) / 2^19.
        let current_lsb_a = (range.full_scale_v() / self.r_shunt_ohms) / 524_288.0;
        // SHUNT_CAL = cal_mult * 13107.2e6 * Current_LSB * R_shunt.
        let cal_f = range.cal_mult() * 13_107_200_000.0 * current_lsb_a * self.r_shunt_ohms;
        // SHUNT_CAL is a 15-bit value (bit 15 reserved); clamp defensively.
        let cal = if cal_f > 0x7FFF_u16 as f32 {
            0x7FFF
        } else {
            cal_f as u16
        };

        // CONFIG carries the ADCRANGE bit; all other CONFIG fields stay at their
        // reset default of 0. ADC_CONFIG (mode/averaging) is a separate register
        // and is left untouched.
        self.write_reg16(INA228_REG_CONFIG, range.config_bits())?;
        self.write_reg16(INA228_REG_SHUNT_CAL, cal)?;

        self.current_lsb_ma = current_lsb_a * 1000.0;
        // Power [W] = 3.2 * Current_LSB[A] * value → Power [mW] = 3.2 * Current_LSB[mA] * value.
        self.power_lsb_mw = current_lsb_a * 1000.0 * 3.2;
        self.range = range;
        Ok(())
    }

    /// When auto-ranging, switch range based on the just-measured current. The
    /// `Low` range full-scale is the decision boundary, with hysteresis to avoid
    /// chattering near the threshold: step up to `High` at 95 % of the `Low`
    /// full-scale, step back down to `Low` once safely under 85 % of it.
    fn update_range(&mut self, current_ma: f32) -> Result<(), Error<I2C::Error>> {
        let mag = if current_ma < 0.0 {
            -current_ma
        } else {
            current_ma
        };
        let low_full_scale_ma = (Ina228Range::Low.full_scale_v() / self.r_shunt_ohms) * 1000.0;
        match self.range {
            Ina228Range::Low if mag >= low_full_scale_ma * 0.95 => {
                self.apply_range(Ina228Range::High)
            }
            Ina228Range::High if mag <= low_full_scale_ma * 0.85 => {
                self.apply_range(Ina228Range::Low)
            }
            _ => Ok(()),
        }
    }

    pub fn read(&mut self) -> Result<Measurement, Error<I2C::Error>> {
        // VBUS: 24-bit register, 20-bit unsigned result in bits [23:4], LSB = 195.3125 µV.
        let vbus = self.read_reg24(INA228_REG_VBUS)? >> 4;
        let bus_voltage_mv = (vbus as f32) * 0.195_312_5;

        // CURRENT: 24-bit register, 20-bit two's-complement result in bits [23:4].
        let current_val = Self::sign_extend_20(self.read_reg24(INA228_REG_CURRENT)? >> 4);
        let current_ma = (current_val as f32) * self.current_lsb_ma;

        // POWER: 24-bit unsigned register.
        let power_raw = self.read_reg24(INA228_REG_POWER)?;
        let power_mw = (power_raw as f32) * self.power_lsb_mw;

        // Re-range for the next read. The new range takes effect on the following
        // conversion, so this reading is reported in the range it was taken in.
        if self.auto_range {
            self.update_range(current_ma)?;
        }

        Ok(Measurement {
            bus_voltage_mv,
            current_ma,
            power_mw,
        })
    }

    /// Returns raw register values useful for verifying calibration and shunt measurement.
    ///
    /// Fields: (device_id, adc_config, shunt_cal, current_raw [sign-extended 20-bit])
    pub fn read_diagnostics(&mut self) -> Result<(u16, u16, u16, i32), Error<I2C::Error>> {
        let device_id = self.read_reg16(INA228_REG_DEVICE_ID)?;
        let adc_config = self.read_reg16(INA228_REG_ADC_CONFIG)?;
        let shunt_cal = self.read_reg16(INA228_REG_SHUNT_CAL)?;
        let current_raw = Self::sign_extend_20(self.read_reg24(INA228_REG_CURRENT)? >> 4);
        Ok((device_id, adc_config, shunt_cal, current_raw))
    }

    /// Sign-extends a 20-bit two's-complement value (held in the low 20 bits of `v`).
    fn sign_extend_20(v: u32) -> i32 {
        if v & 0x8_0000 != 0 {
            (v | 0xFFF0_0000) as i32
        } else {
            v as i32
        }
    }

    /// Reads a 16-bit register (config / calibration / id registers).
    fn read_reg16(&mut self, reg: u8) -> Result<u16, Error<I2C::Error>> {
        let mut buf = [0u8; 2];
        self.i2c
            .write_read(self.addr, &[reg], &mut buf)
            .map_err(Error::I2c)?;
        Ok(u16::from_be_bytes(buf))
    }

    /// Reads a 24-bit conversion-result register into the low 24 bits of a u32.
    fn read_reg24(&mut self, reg: u8) -> Result<u32, Error<I2C::Error>> {
        let mut buf = [0u8; 3];
        self.i2c
            .write_read(self.addr, &[reg], &mut buf)
            .map_err(Error::I2c)?;
        Ok(u32::from_be_bytes([0, buf[0], buf[1], buf[2]]))
    }

    fn write_reg16(&mut self, reg: u8, val: u16) -> Result<(), Error<I2C::Error>> {
        let b = val.to_be_bytes();
        self.i2c
            .write(self.addr, &[reg, b[0], b[1]])
            .map_err(Error::I2c)
    }
}
