//! Build script: reads the board spec (boards/README.md), checks it against
//! `board.schema.yaml`, and writes `$OUT_DIR/board.rs`, the port table and part pins that
//! `config.rs` includes. Sets `cfg(multiport)` for a table of more than one row, the
//! `spec_*` flags of `boardspec::build::emit`, and `cfg(probe)` for a normal probe build,
//! one without either bring-up test feature (`test-pins`, `test-swd`). Also passes the
//! binary its linker arguments.

use std::fmt::Write as _;
use std::path::PathBuf;

use boardspec::{Spec, build};

/// The most port rows a spec may have: `DAP_Vendor5` reports the polled ports as a
/// 32-bit mask.
const MAX_PORTS: usize = 32;

fn main() {
    println!("cargo::rustc-check-cfg=cfg(probe)");
    println!("cargo::rustc-check-cfg=cfg(multiport)");
    // `emit` declares only the flags of the specs in the directory, which may have no
    // board with these parts.
    println!("cargo::rustc-check-cfg=cfg(spec_led)");
    println!("cargo::rustc-check-cfg=cfg(spec_current_monitor)");
    let test = ["CARGO_FEATURE_TEST_PINS", "CARGO_FEATURE_TEST_SWD"]
        .iter()
        .any(|f| std::env::var_os(f).is_some());
    if !test {
        println!("cargo::rustc-cfg=probe");
    }

    let spec = build::emit().unwrap_or_else(|e| build::fail(&e));
    build::check(&spec, "board.schema.yaml").unwrap_or_else(|e| build::fail(&e));
    let board = Board::read(&spec)
        .unwrap_or_else(|e| build::fail(&format!("board spec {}: {e}", spec.name())));
    if board.ports.len() > 1 {
        println!("cargo::rustc-cfg=multiport");
    }

    let out = PathBuf::from(std::env::var_os("OUT_DIR").expect("cargo sets OUT_DIR"));
    let file = out.join("board.rs");
    std::fs::write(&file, board.to_rust(spec.name()))
        .unwrap_or_else(|e| build::fail(&format!("{}: {e}", file.display())));

    link_args();
}

/// Puts linkall.x last among the binary's linker scripts and turns off ld's RWX-segment
/// warning, which esp-hal's linker script always triggers.
fn link_args() {
    // linkall.x must be the last linker script, or flip-link may misbehave.
    println!("cargo:rustc-link-arg=-Tlinkall.x");

    // esp-hal 1.0's esp32s3.x starts the flash-mapped code region with `.rotext_dummy`, a
    // NOLOAD section with flags WA that only reserves address space so `.text` doesn't
    // overlap `.rodata`. ld merges it into the `.text` segment, which then reads as RWX,
    // though the reservation holds no data and `.text` runs from flash. Turning off only this
    // warning keeps every other linker message visible (CI treats them as errors).
    println!("cargo:rustc-link-arg-bins=-Wl,--no-warn-rwx-segments");
}

/// One row of the port table, as GPIO numbers.
struct Port {
    swclk: u8,
    swdio: u8,
    swdio_sense: u8,
    nreset: Option<u8>,
    enable: Option<u8>,
}

/// The current monitor's facts.
struct Monitor {
    /// The `InaModel` variant.
    model: &'static str,
    scl: u8,
    sda: u8,
    shunt_ohms: f32,
    addr: u8,
}

/// What the firmware takes from the spec.
struct Board {
    ports: Vec<Port>,
    led: Option<u8>,
    port_leds: Option<u8>,
    port_button: Option<u8>,
    monitor: Option<Monitor>,
}

impl Board {
    /// Reads the facts from a spec that fits the schema. Fails on a port table with gaps or
    /// too many rows, a row without its three SWD pads, a pin not written `GPIOn`, or a
    /// shunt or address that isn't a number.
    fn read(spec: &Spec) -> Result<Board, String> {
        let ports = port_rows(spec)?
            .into_iter()
            .map(|i| {
                let pad = |name: &str| -> Result<u8, String> {
                    let path = format!("port.{i}.{name}");
                    let value = spec.try_get(&path).ok_or_else(|| {
                        format!(
                            "{path}: missing (every port row needs swclk, swdio and swdio_sense)"
                        )
                    })?;
                    gpio(&path, value)
                };
                Ok(Port {
                    swclk: pad("swclk")?,
                    swdio: pad("swdio")?,
                    swdio_sense: pad("swdio_sense")?,
                    nreset: pin(spec, &format!("port.{i}.nreset"))?,
                    enable: pin(spec, &format!("port.{i}.enable"))?,
                })
            })
            .collect::<Result<Vec<_>, String>>()?;
        let monitor = match spec.try_get("current_monitor.model") {
            None => None,
            Some(model) => Some(Monitor {
                model: match model {
                    "ina219" => "Ina219",
                    "ina226" => "Ina226",
                    _ => "Ina228",
                },
                scl: gpio(
                    "current_monitor.scl_pin",
                    fact(spec, "current_monitor.scl_pin")?,
                )?,
                sda: gpio(
                    "current_monitor.sda_pin",
                    fact(spec, "current_monitor.sda_pin")?,
                )?,
                shunt_ohms: shunt(fact(spec, "current_monitor.shunt_ohms")?)?,
                addr: i2c_addr(fact(spec, "current_monitor.addr")?)?,
            }),
        };
        Ok(Board {
            ports,
            led: pin(spec, "led.data_pin")?,
            port_leds: pin(spec, "port_leds.data_pin")?,
            port_button: pin(spec, "port_button.pin")?,
            monitor,
        })
    }

    /// The Rust source of `board.rs`.
    fn to_rust(&self, name: &str) -> String {
        let opt = |p: Option<u8>| p.map_or("None".to_string(), |n| format!("Some({n})"));
        let mut s = String::new();
        let w = &mut s;
        writeln!(
            w,
            "// Generated by swd-probe/build.rs from the board spec `{name}`."
        )
        .unwrap();
        writeln!(w).unwrap();
        writeln!(
            w,
            "/// The board spec this build is for (`BOARDSPEC_BOARD`)."
        )
        .unwrap();
        writeln!(w, "pub const BOARD: &str = {name:?};").unwrap();
        writeln!(w).unwrap();
        writeln!(w, "/// The port table, from the spec's `port.N` rows.").unwrap();
        writeln!(w, "#[rustfmt::skip]").unwrap();
        writeln!(w, "pub const PORTS: [Port; {}] = [", self.ports.len()).unwrap();
        writeln!(
            w,
            "    // SAFETY (`Pins::new`): the checks in pins.rs keep every pad a GPIO the \
             chip has, off USB,\n    // flash and every other pin the firmware uses, and \
             the port code touches a row's SWD\n    // pads only while the driver is off them."
        )
        .unwrap();
        for p in &self.ports {
            writeln!(
                w,
                "    Port {{ pins: unsafe {{ swd_client::Pins::new({}, {}, {}) }}, nreset: {}, \
                 enable: {} }},",
                p.swclk,
                p.swdio,
                p.swdio_sense,
                opt(p.nreset),
                opt(p.enable)
            )
            .unwrap();
        }
        writeln!(w, "];").unwrap();
        writeln!(w).unwrap();
        writeln!(w, "/// Data pin of the WS2812 status LED (`led.data_pin`).").unwrap();
        writeln!(w, "pub const PIN_NEOPIXEL: Option<u8> = {};", opt(self.led)).unwrap();
        writeln!(
            w,
            "/// Data pin of the per-port WS2812 strip (`port_leds.data_pin`): a chain of \
             `PORT_COUNT`\n/// LEDs, LED *n* showing port *n*, nearest the probe first."
        )
        .unwrap();
        writeln!(
            w,
            "pub const PIN_PORT_LEDS: Option<u8> = {};",
            opt(self.port_leds)
        )
        .unwrap();
        writeln!(
            w,
            "/// Momentary switch to GND (internal pull-up) that cycles the one interface to \
             the next\n/// port (`port_button.pin`; see `HAS_PORT_BUTTON`)."
        )
        .unwrap();
        writeln!(
            w,
            "pub const PIN_PORT_BUTTON: Option<u8> = {};",
            opt(self.port_button)
        )
        .unwrap();
        writeln!(
            w,
            "/// The current monitor (`current_monitor.*`), which the binary runs."
        )
        .unwrap();
        match &self.monitor {
            None => writeln!(
                w,
                "pub const CURRENT_MONITOR: Option<MonitorConfig> = None;"
            ),
            Some(m) => writeln!(
                w,
                "pub const CURRENT_MONITOR: Option<MonitorConfig> = Some(MonitorConfig {{ \
                 model: InaModel::{}, scl: {}, sda: {}, shunt_ohms: {:?}, addr: {:#04x} }});",
                m.model, m.scl, m.sda, m.shunt_ohms, m.addr
            ),
        }
        .unwrap();
        s
    }
}

/// The row numbers of the spec's port table, `0..n`. Fails on a row that isn't a number,
/// a gap, or more than `MAX_PORTS` rows.
fn port_rows(spec: &Spec) -> Result<Vec<usize>, String> {
    let mut rows = std::collections::BTreeSet::new();
    for (path, _) in spec.facts() {
        let Some(rest) = path.strip_prefix("port.") else {
            continue;
        };
        let key = rest.split('.').next().unwrap_or(rest);
        let row = key
            .parse::<usize>()
            .ok()
            .filter(|_| key == "0" || !key.starts_with('0'))
            .ok_or_else(|| format!("port.{key}: port rows are numbered 0, 1, 2, …"))?;
        rows.insert(row);
    }
    let rows: Vec<usize> = rows.into_iter().collect();
    if let Some(gap) = (0..rows.len()).find(|&i| rows[i] != i) {
        return Err(format!(
            "port.{} without port.{gap}: port rows are numbered from 0 with no gaps",
            rows[gap]
        ));
    }
    if rows.len() > MAX_PORTS {
        return Err(format!("{} port rows; the most is {MAX_PORTS}", rows.len()));
    }
    Ok(rows)
}

/// The fact at `path`, which the schema already requires.
fn fact<'a>(spec: &'a Spec, path: &str) -> Result<&'a str, String> {
    spec.get(path).map_err(|e| e.to_string())
}

/// The GPIO at `path`, if the spec has the fact.
fn pin(spec: &Spec, path: &str) -> Result<Option<u8>, String> {
    spec.try_get(path).map(|v| gpio(path, v)).transpose()
}

/// Parses a pin as esp-hal names it, `GPIO<n>`, into `n`.
fn gpio(path: &str, value: &str) -> Result<u8, String> {
    value
        .strip_prefix("GPIO")
        .filter(|n| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()))
        .and_then(|n| n.parse().ok())
        .ok_or_else(|| format!("{path}: {value:?} isn't a GPIO name like GPIO9"))
}

/// Parses `current_monitor.shunt_ohms`: a positive number of ohms.
fn shunt(value: &str) -> Result<f32, String> {
    value
        .parse::<f32>()
        .ok()
        .filter(|r| r.is_finite() && *r > 0.0)
        .ok_or_else(|| {
            format!("current_monitor.shunt_ohms: {value:?} isn't a positive number of ohms")
        })
}

/// Parses `current_monitor.addr`: a 7-bit I²C address, `0x40` or `64`.
fn i2c_addr(value: &str) -> Result<u8, String> {
    let n = match value
        .strip_prefix("0x")
        .or_else(|| value.strip_prefix("0X"))
    {
        Some(hex) => u8::from_str_radix(hex, 16).ok(),
        None => value.parse().ok(),
    };
    n.filter(|&a| a <= 0x7f).ok_or_else(|| {
        format!("current_monitor.addr: {value:?} isn't a 7-bit I2C address like 0x40")
    })
}
