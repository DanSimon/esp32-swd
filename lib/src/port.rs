//! Port pin handling: each port is a row of SWD pins in `config::PORTS` (one row on a
//! single-port build), and `Ports` puts SPI2 on one row at a time. The pins themselves
//! are checked at compile time (`pins.rs`).

#[cfg(feature = "multiport-lines")]
use embassy_sync::{blocking_mutex::raw::NoopRawMutex, mutex::Mutex};
#[cfg(feature = "multiport-lines")]
use embassy_time::{Duration, Timer};
use esp_hal::delay::Delay;
#[cfg(feature = "multiprobe")]
use esp_hal::gpio::Flex;
use esp_hal::gpio::{AnyPin, Level, Output, OutputConfig};
#[cfg(feature = "multiport-lines")]
use esp_hal::gpio::{Input, InputConfig, Pull};

#[cfg(feature = "multiport-lines")]
use crate::config::PIN_PORT_BUTTON;
use crate::config::{PORT_COUNT, PORTS};
#[cfg(feature = "multiport")]
use crate::dap::Wire;
use crate::dap::swd::SwdDriver;
#[cfg(feature = "multiport-lines")]
use crate::dap::{PortSession, Probe};

/// Every port's bit in `Ports::polled`.
const ALL_PORTS: u32 = u32::MAX >> (32 - PORT_COUNT);

/// Time for a board to settle after its enable pin changes.
const SETTLE_MS: u32 = 5;
/// How long the button must read the same level to count as a press.
#[cfg(feature = "multiport-lines")]
const DEBOUNCE_MS: u64 = 30;
#[cfg(feature = "multiport-lines")]
const BUTTON_POLL_MS: u64 = 10;

/// Whether each port is polled from boot: every port with the `poll` feature, none
/// without it.
const POLLED_AT_BOOT: bool = cfg!(feature = "poll");

/// The enable pins, which port is on the wire and which ports are polled. In
/// `multiprobe` it also keeps every port's nRESET, so a reset a host holds stays held
/// while another port has the wire.
///
/// `Ports::new` connects SPI2 to port 0 at boot. In the multiport modes, moving the
/// wire onto a port moves SPI2 onto its pads and holds every SWCLK pad off the wire
/// low: lines mode selects one port at a time (by host command or a button that cycles
/// ports); `multiprobe` routes the wire to each USB interface's own port for each of
/// its commands. Which ports the poll task may look at is a per-port setting that
/// outlasts host sessions and port switches.
pub struct Ports {
    enables: [Option<Output<'static>>; PORT_COUNT],
    /// Each port's nRESET while it's off the wire; the port on the wire has lent its own
    /// to the driver.
    #[cfg(feature = "multiprobe")]
    nresets: [Option<Flex<'static>>; PORT_COUNT],
    selected: usize,
    /// Bit *n* set: the poll task may look at port *n* (`DAP_Vendor5`). Not saved: a
    /// reboot starts from `POLLED_AT_BOOT`.
    polled: u32,
}

impl Ports {
    /// Take the enable pins and connect `swd`, which starts on no pads, to port 0. A
    /// single-port or lines-mode build enables only port 0's board, before its lines go
    /// on (the order `select` uses); `multiprobe` enables every board, for good. Every
    /// other port's SWCLK is held low from boot, as moving the wire away leaves it.
    pub fn new(swd: &mut SwdDriver) -> Self {
        let enables = core::array::from_fn(|i| {
            PORTS[i].enable.map(|n| {
                // SAFETY: the table checks give every enable pin to one port only, and
                // keep it off every other pin the probe uses, so nothing aliases it.
                let pin = unsafe { AnyPin::steal(n) };
                Output::new(pin, Level::Low, OutputConfig::default())
            })
        });
        let mut ports = Self {
            enables,
            #[cfg(feature = "multiprobe")]
            nresets: core::array::from_fn(|i| PORTS[i].nreset.map(crate::dap::swd::nreset_pad)),
            selected: 0,
            polled: if POLLED_AT_BOOT { ALL_PORTS } else { 0 },
        };
        for row in &PORTS[1..] {
            if row.swclk != PORTS[0].swclk {
                hold_low(row.swclk);
            }
        }
        #[cfg(not(feature = "multiprobe"))]
        ports.enable(0, true);
        #[cfg(feature = "multiprobe")]
        for i in 0..PORT_COUNT {
            ports.enable(i, true);
        }
        swd.connect_port(&PORTS[0]);
        #[cfg(feature = "multiprobe")]
        swd.swap_nreset(ports.nresets[0].take());
        ports
    }

    pub fn selected(&self) -> usize {
        self.selected
    }

    /// Whether the poll task may look at `port`.
    pub fn polled(&self, port: usize) -> bool {
        self.polled & 1 << port != 0
    }

    /// Bit *n* set while port *n* is polled.
    pub fn polled_mask(&self) -> u32 {
        self.polled
    }

    /// Let the poll task look at `port`, or keep it off.
    pub fn set_polled(&mut self, port: usize, on: bool) {
        if on {
            self.polled |= 1 << port;
        } else {
            self.polled &= !(1 << port);
        }
    }

    /// Drive `port`'s enable pin, if it has one, and wait for the board to settle.
    fn enable(&mut self, port: usize, on: bool) {
        if let Some(pin) = &mut self.enables[port] {
            pin.set_level(Level::from(on));
            Delay::new().delay_millis(SETTLE_MS);
        }
    }
}

/// Move SPI2 from the selected port's pads onto `to`'s, holding the old SWCLK low.
/// `between` runs once every line that moves is off and before any is on again.
#[cfg(feature = "multiport")]
fn move_wire(wire: &mut Wire, to: usize, between: impl FnOnce(&mut Ports, usize)) {
    let from = wire.ports.selected;
    let swd = &mut wire.adiv5.swd;
    swd.release_lines(&PORTS[from], &PORTS[to]);
    // A shared SWCLK stays on SPI2 (`release_lines` leaves it alone).
    if PORTS[from].swclk != PORTS[to].swclk {
        hold_low(PORTS[from].swclk);
    }
    between(&mut wire.ports, from);
    swd.connect_lines(&PORTS[from], &PORTS[to]);
    wire.ports.selected = to;
}

/// Switch the wire to `port`. Returns false if `port` is out of range. Ends `session`,
/// the host's, since it was talking to another board (which releases its nRESET).
#[cfg(feature = "multiport-lines")]
pub fn select(wire: &mut Wire, session: &mut PortSession, port: usize) -> bool {
    if port >= PORT_COUNT {
        return false;
    }
    if port == wire.ports.selected {
        return true;
    }
    let old = wire.ports.selected;
    session.end(&mut wire.adiv5.swd);
    // Lines come off before the old board's power goes down, so it isn't fed through
    // them, and go on after the new board's comes up.
    move_wire(wire, port, |ports, old| {
        ports.enable(old, false);
        ports.enable(port, true);
    });
    // What the poll task saw was the old board.
    session.target = crate::dap::Target::Unknown;
    crate::led::set_state(old, crate::led::ProbeState::Off);
    let state = if wire.ports.polled(port) {
        crate::led::ProbeState::Idle
    } else {
        crate::led::ProbeState::Off
    };
    crate::led::set_state(port, state);
    true
}

/// Put `port` on the wire for one of its interface's commands (or a poll), keeping every
/// session and enable as it is. With its own SWCLK, a board off the wire sees no clock
/// edges, so its SWD state just pauses where its host left it. Its nRESET stays on its
/// own pad, at whatever level its host left it.
#[cfg(feature = "multiprobe")]
pub fn route(wire: &mut Wire, port: usize) {
    if port == wire.ports.selected {
        return;
    }
    let lent = wire.adiv5.swd.swap_nreset(None);
    wire.ports.nresets[wire.ports.selected] = lent;
    move_wire(wire, port, |_, _| {});
    let nreset = wire.ports.nresets[port].take();
    wire.adiv5.swd.swap_nreset(nreset);
}

/// Drive SWCLK pad `n` low as a plain GPIO, so a board off the wire sees no clock
/// edges: with its own SWCLK, its SWD state just pauses where its host left it. Takes
/// the pad off SPI2, so only call it for a pad that isn't on the wire.
fn hold_low(n: u8) {
    // SAFETY: `n` is a `PORTS` SWCLK pad not connected to SPI2, and the table's compile
    // checks keep it off every other pin the probe uses. Dropping the `Flex` leaves the
    // pad as set.
    let mut clk = esp_hal::gpio::Flex::new(unsafe { AnyPin::steal(n) });
    clk.set_low();
    clk.set_output_enable(true);
}

/// Cycles to the next port on each debounced press of the button (active low).
#[cfg(feature = "multiport-lines")]
pub async fn port_button_task(probe: &'static Mutex<NoopRawMutex, Probe>) {
    // SAFETY: the button GPIO is used only here.
    let pin = unsafe { AnyPin::steal(PIN_PORT_BUTTON) };
    let button = Input::new(pin, InputConfig::default().with_pull(Pull::Up));
    loop {
        while button.is_high() {
            Timer::after(Duration::from_millis(BUTTON_POLL_MS)).await;
        }
        Timer::after(Duration::from_millis(DEBOUNCE_MS)).await;
        if button.is_low() {
            let mut probe = probe.lock().await;
            let Probe { wire, sessions, .. } = &mut *probe;
            let next = (wire.ports.selected() + 1) % PORT_COUNT;
            select(wire, &mut sessions[0], next);
            drop(probe);
            while button.is_low() {
                Timer::after(Duration::from_millis(BUTTON_POLL_MS)).await;
            }
            Timer::after(Duration::from_millis(DEBOUNCE_MS)).await;
        }
    }
}
