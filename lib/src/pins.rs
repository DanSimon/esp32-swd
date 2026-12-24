//! Compile-time checks on the board's wiring, from its spec through `config.rs`. The
//! firmware takes pads by number (`AnyPin::steal`), so these checks are what keep two uses
//! off one GPIO and every pin on a GPIO the ESP32-S3 has. Their messages name the spec's
//! facts.

use crate::config::{
    CURRENT_MONITOR, HAS_PORT_BUTTON, INTERFACES, MAX_INTERFACES, MULTI_INTERFACE, PIN_NEOPIXEL,
    PIN_PORT_BUTTON, PIN_PORT_LEDS, PIN_USB_DM, PIN_USB_DP, PORT_COUNT, PORTS, Port,
};

/// The current monitor's I²C clock and data pins, if the board has one.
const I2C_SCL: Option<u8> = match CURRENT_MONITOR {
    Some(m) => Some(m.scl),
    None => None,
};
const I2C_SDA: Option<u8> = match CURRENT_MONITOR {
    Some(m) => Some(m.sda),
    None => None,
};
/// The port button's pin, if the build uses one (`HAS_PORT_BUTTON`).
const BUTTON: Option<u8> = if HAS_PORT_BUTTON {
    PIN_PORT_BUTTON
} else {
    None
};

/// The pins outside the port table: status LED, strip, port button, I²C clock and data.
const PARTS: [Option<u8>; 5] = [PIN_NEOPIXEL, PIN_PORT_LEDS, BUTTON, I2C_SCL, I2C_SDA];

/// What a GPIO does in a port row.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Role {
    Swclk,
    Swdio,
    Sense,
    Nreset,
    Enable,
}

/// Returns field `f` of `port` as `(role, pin)`, the five fields in order.
const fn field(port: &Port, f: usize) -> (Role, Option<u8>) {
    match f {
        0 => (Role::Swclk, Some(port.pins.swclk())),
        1 => (Role::Swdio, Some(port.pins.swdio())),
        2 => (Role::Sense, Some(port.pins.swdio_sense())),
        3 => (Role::Nreset, port.nreset),
        _ => (Role::Enable, port.enable),
    }
}
const FIELDS: usize = 5;

/// Returns whether two table entries on the same GPIO may share it.
const fn may_share(i: usize, a: Role, j: usize, b: Role) -> bool {
    let same_port = i == j;
    let sense_on_swdio = matches!(
        (a, b),
        (Role::Swdio, Role::Sense) | (Role::Sense, Role::Swdio)
    );
    if sense_on_swdio {
        // One pad driving and reading its own port's SWDIO.
        return same_port;
    }
    if a as u8 != b as u8 {
        return false;
    }
    match a {
        // Each port has its own SWDIO and enable pin.
        Role::Enable | Role::Swdio | Role::Sense => false,
        // One interface may share a clock or reset, since only its port has a session;
        // several may not (see docs/multiport.md#the-port-table).
        Role::Swclk | Role::Nreset => !MULTI_INTERFACE,
    }
}

/// Every pair of table entries on one GPIO is allowed (see `may_share`).
const fn roles_are_consistent() -> bool {
    let mut n = 0;
    while n < PORT_COUNT * FIELDS {
        let (i, fa) = (n / FIELDS, n % FIELDS);
        let (a, pa) = field(&PORTS[i], fa);
        let mut m = n + 1;
        while m < PORT_COUNT * FIELDS {
            let (j, fb) = (m / FIELDS, m % FIELDS);
            let (b, pb) = field(&PORTS[j], fb);
            if let (Some(pa), Some(pb)) = (pa, pb)
                && pa == pb
                && !may_share(i, a, j, b)
            {
                return false;
            }
            m += 1;
        }
        n += 1;
    }
    true
}

/// No table pin is `pin`.
const fn table_avoids(pin: u8) -> bool {
    let mut n = 0;
    while n < PORT_COUNT * FIELDS {
        if let (_, Some(p)) = field(&PORTS[n / FIELDS], n % FIELDS)
            && p == pin
        {
            return false;
        }
        n += 1;
    }
    true
}

/// No table pin is `pin`, if the board has it.
const fn table_avoids_part(pin: Option<u8>) -> bool {
    match pin {
        Some(p) => table_avoids(p),
        None => true,
    }
}

/// `pin` is a GPIO the ESP32-S3 has.
const fn exists(pin: u8) -> bool {
    pin <= 21 || (pin >= 26 && pin <= 48)
}

/// `pin` is one of the SPI flash/PSRAM pads.
const fn is_flash(pin: u8) -> bool {
    pin >= 26 && pin <= 32
}

/// Every table pin is a GPIO the chip has.
const fn table_pins_exist() -> bool {
    let mut n = 0;
    while n < PORT_COUNT * FIELDS {
        if let (_, Some(p)) = field(&PORTS[n / FIELDS], n % FIELDS)
            && !exists(p)
        {
            return false;
        }
        n += 1;
    }
    true
}

/// No table pin is USB or the SPI flash/PSRAM.
const fn avoids_reserved() -> bool {
    let mut pin = 26;
    while pin <= 32 {
        if !table_avoids(pin) {
            return false;
        }
        pin += 1;
    }
    table_avoids(PIN_USB_DM) && table_avoids(PIN_USB_DP)
}

/// `pin`, if the board has it, exists and isn't USB or flash.
const fn is_usable(pin: Option<u8>) -> bool {
    match pin {
        Some(p) => exists(p) && !is_flash(p) && p != PIN_USB_DM && p != PIN_USB_DP,
        None => true,
    }
}

/// Every part pin is usable (see `is_usable`).
const fn parts_are_usable() -> bool {
    let mut i = 0;
    while i < PARTS.len() {
        if !is_usable(PARTS[i]) {
            return false;
        }
        i += 1;
    }
    true
}

/// No two parts share a pin.
const fn parts_are_distinct() -> bool {
    let mut i = 0;
    while i < PARTS.len() {
        let mut j = i + 1;
        while j < PARTS.len() {
            if let (Some(a), Some(b)) = (PARTS[i], PARTS[j])
                && a == b
            {
                return false;
            }
            j += 1;
        }
        i += 1;
    }
    true
}

const _: () = assert!(PORT_COUNT > 0, "the spec has no port.0");
const _: () = assert!(
    table_pins_exist(),
    "a port.N pin is a GPIO the ESP32-S3 doesn't have (it has 0-21 and 26-48)"
);
const _: () = assert!(
    roles_are_consistent(),
    "the port table gives a GPIO two roles, or shares an enable pin or a SWDIO or sense pad \
     (or, with more than one interface, a SWCLK or nRESET)"
);
const _: () = assert!(
    INTERFACES >= 1 && INTERFACES <= MAX_INTERFACES,
    "ESP32_SWD_INTERFACES must be from 1 to 4 (USB endpoints)"
);
const _: () = assert!(
    INTERFACES <= PORT_COUNT,
    "ESP32_SWD_INTERFACES is more than the port count (the spec's port.N rows)"
);
const _: () = assert!(
    avoids_reserved(),
    "a port.N pin is a reserved one: USB (GPIO19, GPIO20) or flash (GPIO26-32)"
);
const _: () = assert!(
    table_avoids_part(PIN_NEOPIXEL),
    "a port.N pin is the status LED's led.data_pin"
);
const _: () = assert!(
    table_avoids_part(PIN_PORT_LEDS),
    "a port.N pin is the LED strip's port_leds.data_pin"
);
const _: () = assert!(
    table_avoids_part(BUTTON),
    "a port.N pin is the port button's port_button.pin"
);
const _: () = assert!(
    table_avoids_part(I2C_SCL) && table_avoids_part(I2C_SDA),
    "a port.N pin is the current monitor's current_monitor.scl_pin or sda_pin; the \
     blocks/multiport-4 table uses GPIO8 and GPIO9, so a current monitor on it needs \
     other pins"
);
const _: () = assert!(
    parts_are_usable(),
    "led.data_pin, port_leds.data_pin, port_button.pin or current_monitor.scl_pin/sda_pin \
     is a GPIO the ESP32-S3 doesn't have, or a reserved one: USB (GPIO19, GPIO20) or flash \
     (GPIO26-32)"
);
const _: () = assert!(
    parts_are_distinct(),
    "two of led.data_pin, port_leds.data_pin, port_button.pin and \
     current_monitor.scl_pin/sda_pin are the same GPIO"
);
