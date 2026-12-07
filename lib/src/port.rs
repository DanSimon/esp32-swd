//! Target ports: `Ports` puts SPI2 on one `config::PORTS` row at a time and keeps each
//! interface's route, each port's enable pin and polling flag; `select` moves an
//! interface to another port and `route` puts an interface's port on the wire.

#[cfg(feature = "multiport")]
use embassy_sync::{blocking_mutex::raw::NoopRawMutex, mutex::Mutex};
#[cfg(feature = "multiport")]
use embassy_time::{Duration, Timer};
use esp_hal::delay::Delay;
#[cfg(feature = "multiport")]
use esp_hal::gpio::Flex;
use esp_hal::gpio::{AnyPin, Level, Output, OutputConfig};
#[cfg(feature = "multiport")]
use esp_hal::gpio::{Input, InputConfig, Pull};

#[cfg(feature = "multiport")]
use crate::config::{HAS_PORT_BUTTON, MULTI_INTERFACE, PIN_PORT_BUTTON};
use crate::config::{INTERFACES, PORT_COUNT, PORTS};
use crate::dap::swd::SwdDriver;
#[cfg(feature = "multiport")]
use crate::dap::{PortSession, Probe, Wire};

/// Every port's bit in `Ports::polled`.
const ALL_PORTS: u32 = u32::MAX >> (32 - PORT_COUNT);

/// Time for a board to settle after its enable pin changes.
const SETTLE_MS: u32 = 5;
/// How long the button must read the same level to count as a press.
#[cfg(feature = "multiport")]
const DEBOUNCE_MS: u64 = 30;
#[cfg(feature = "multiport")]
const BUTTON_POLL_MS: u64 = 10;

/// Whether every port is polled from boot (else none is).
const POLLED_AT_BOOT: bool = cfg!(feature = "poll");

/// The enable pins, each interface's port, which port is on the wire and which ports are
/// polled. With more than one interface it also keeps every port's nRESET, so a reset a
/// host holds stays held while another port has the wire. Polling flags outlast host
/// sessions and port switches.
pub struct Ports {
    enables: [Option<Output<'static>>; PORT_COUNT],
    /// Each port's nRESET while it's off the wire, with more than one interface; the port
    /// on the wire has lent its own to the driver. All `None` with one interface, whose
    /// driver moves nRESET with the other lines.
    #[cfg(feature = "multiport")]
    nresets: [Option<Flex<'static>>; PORT_COUNT],
    /// Interface *i*'s port. No two interfaces share a port.
    routes: [usize; INTERFACES],
    selected: usize,
    /// Bit *n* set: the poll task may look at port *n* (`DAP_Vendor5`). Not saved: a
    /// reboot starts from `POLLED_AT_BOOT`.
    polled: u32,
}

impl Ports {
    /// Takes the enable pins and connects `swd`, which starts on no pads, to port 0.
    /// Routes interface *i* to port *i* and enables those ports' boards, before any line
    /// goes on (the order `select` uses). Every other port's SWCLK is held low, as moving
    /// the wire away leaves it.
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
            #[cfg(feature = "multiport")]
            nresets: core::array::from_fn(|i| match PORTS[i].nreset {
                Some(n) if MULTI_INTERFACE => Some(crate::dap::swd::nreset_pad(n)),
                _ => None,
            }),
            routes: core::array::from_fn(|i| i),
            selected: 0,
            polled: if POLLED_AT_BOOT { ALL_PORTS } else { 0 },
        };
        for row in &PORTS[1..] {
            if row.swclk != PORTS[0].swclk {
                hold_low(row.swclk);
            }
        }
        for i in 0..INTERFACES {
            ports.enable(i, true);
        }
        swd.connect_port(&PORTS[0]);
        #[cfg(feature = "multiport")]
        if MULTI_INTERFACE {
            swd.swap_nreset(ports.nresets[0].take());
        }
        ports
    }

    /// Returns the port on the wire.
    pub fn selected(&self) -> usize {
        self.selected
    }

    /// Returns interface `i`'s port.
    pub fn route(&self, i: usize) -> usize {
        self.routes[i]
    }

    /// Returns every interface's port, in interface order.
    pub fn routes(&self) -> &[usize; INTERFACES] {
        &self.routes
    }

    /// Returns whether the poll task may look at `port`.
    pub fn polled(&self, port: usize) -> bool {
        self.polled & 1 << port != 0
    }

    /// Returns the polled ports as a mask, bit *n* for port *n*.
    pub fn polled_mask(&self) -> u32 {
        self.polled
    }

    /// Lets the poll task look at `port`, or keeps it off.
    pub fn set_polled(&mut self, port: usize, on: bool) {
        if on {
            self.polled |= 1 << port;
        } else {
            self.polled &= !(1 << port);
        }
    }

    /// Drives `port`'s enable pin, if it has one, and waits for the board to settle.
    fn enable(&mut self, port: usize, on: bool) {
        if let Some(pin) = &mut self.enables[port] {
            pin.set_level(Level::from(on));
            Delay::new().delay_millis(SETTLE_MS);
        }
    }
}

/// Why `select` refused a port.
#[cfg(feature = "multiport")]
pub enum Refused {
    /// Past the last port.
    OutOfRange,
    /// Another interface is routed there.
    Held,
}

/// Moves SPI2 from the selected port's pads onto `to`'s, holding the old SWCLK low.
/// `between` runs once every line that moves is off and before any is on again. With more
/// than one interface, the old port takes back the nRESET it lent the driver and `to`
/// lends its own; with one, nRESET moves with the other lines.
#[cfg(feature = "multiport")]
fn move_wire(wire: &mut Wire, to: usize, between: impl FnOnce(&mut Ports, usize)) {
    let from = wire.ports.selected;
    let swd = &mut wire.adiv5.swd;
    if MULTI_INTERFACE {
        wire.ports.nresets[from] = swd.swap_nreset(None);
    }
    // Leaves the old SWCLK driven low; a shared one stays on SPI2.
    swd.release_lines(&PORTS[from], &PORTS[to]);
    between(&mut wire.ports, from);
    swd.connect_lines(&PORTS[from], &PORTS[to]);
    if MULTI_INTERFACE {
        swd.swap_nreset(wire.ports.nresets[to].take());
    }
    wire.ports.selected = to;
}

/// Routes interface `i` to `port`, with the wire on `i`'s port as `Probe::bind` leaves it.
/// Ends `session`, interface `i`'s, since it was talking to another board (which releases
/// its nRESET). Refuses a port past the last or one another interface holds, changing
/// nothing; `port` already being `i`'s is not a move.
#[cfg(feature = "multiport")]
pub fn select(
    wire: &mut Wire,
    session: &mut PortSession,
    i: usize,
    port: usize,
) -> Result<(), Refused> {
    if port >= PORT_COUNT {
        return Err(Refused::OutOfRange);
    }
    let old = wire.ports.routes[i];
    if port == old {
        return Ok(());
    }
    if wire.ports.routes.contains(&port) {
        return Err(Refused::Held);
    }
    route(wire, old);
    session.end(&mut wire.adiv5.swd);
    // Lines come off before the old board's power goes down, so it isn't fed through
    // them, and go on after the new board's comes up.
    move_wire(wire, port, |ports, old| {
        ports.enable(old, false);
        ports.enable(port, true);
    });
    wire.ports.routes[i] = port;
    // What the poll task saw was the old board.
    session.target = crate::dap::Target::Unknown;
    crate::led::set_state(old, crate::led::ProbeState::Off);
    let state = if wire.ports.polled(port) {
        crate::led::ProbeState::Idle
    } else {
        crate::led::ProbeState::Off
    };
    crate::led::set_state(port, state);
    Ok(())
}

/// Puts `port` on the wire for one of its interface's commands (or a poll), keeping every
/// session, route and enable as it is. A board off the wire sees no clock edges on its
/// own SWCLK, so its SWD state pauses where its host left it, and its nRESET stays on its
/// own pad at the level its host left. Only for more than one interface: with one, the
/// wire is always on the interface's port.
#[cfg(feature = "multiport")]
pub fn route(wire: &mut Wire, port: usize) {
    if port != wire.ports.selected {
        move_wire(wire, port, |_, _| {});
    }
}

/// Drives SWCLK pad `n` low as a plain GPIO, so its board sees no clock edges. Only for
/// the pads not on SPI2 at boot; a port switch keeps the others low itself.
fn hold_low(n: u8) {
    // SAFETY: `n` is a `PORTS` SWCLK pad not connected to SPI2, and the table's compile
    // checks keep it off every other pin the probe uses. Dropping the `Flex` leaves the
    // pad as set.
    let mut clk = esp_hal::gpio::Flex::new(unsafe { AnyPin::steal(n) });
    clk.set_low();
    clk.set_output_enable(true);
}

/// Cycles the one interface to the next port on each debounced press of the button
/// (active low). Returns at once on a build without the button (`HAS_PORT_BUTTON`).
#[cfg(feature = "multiport")]
pub async fn port_button_task(probe: &'static Mutex<NoopRawMutex, Probe>) {
    if !HAS_PORT_BUTTON {
        return;
    }
    // SAFETY: the button GPIO is used only here, and the pin checks keep it off the table.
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
            let next = (wire.ports.route(0) + 1) % PORT_COUNT;
            // One interface holds no port another could, so this never refuses.
            let _ = select(wire, &mut sessions[0], 0, next);
            drop(probe);
            while button.is_low() {
                Timer::after(Duration::from_millis(BUTTON_POLL_MS)).await;
            }
            Timer::after(Duration::from_millis(DEBOUNCE_MS)).await;
        }
    }
}
