//! Compile-time checks on the pin assignments in `config.rs`, run in every build. The
//! firmware takes these pads by number (`AnyPin::steal`), so these checks are what keep
//! any two uses off the same GPIO, and every pin on a GPIO the ESP32-S3 has.

use crate::config::{
    PIN_I2C_SCL, PIN_I2C_SDA, PIN_NEOPIXEL, PIN_PORT_BUTTON, PIN_USB_DM, PIN_USB_DP, PORT_COUNT,
    PORTS, Port,
};

#[cfg(all(
    feature = "multiport",
    not(any(feature = "multiport-lines", feature = "multiprobe"))
))]
compile_error!("`multiport` is internal: enable `multiport-lines` or `multiprobe`");
#[cfg(all(feature = "multiport-lines", feature = "multiprobe"))]
compile_error!("`multiport-lines` and `multiprobe` are mutually exclusive");

/// What a GPIO does in a port row.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Role {
    Swclk,
    Swdio,
    Sense,
    Nreset,
    Enable,
}

/// Field `f` of `port` as `(role, pin)`, for the five fields in order.
const fn field(port: &Port, f: usize) -> (Role, Option<u8>) {
    match f {
        0 => (Role::Swclk, Some(port.swclk)),
        1 => (Role::Swdio, Some(port.swdio)),
        2 => (Role::Sense, Some(port.swdio_sense)),
        3 => (Role::Nreset, port.nreset),
        _ => (Role::Enable, port.enable),
    }
}
const FIELDS: usize = 5;

/// Whether two table entries on the same GPIO are allowed to share it.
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
        // Lines mode may share a clock or reset between boards, since only the selected
        // one has a session. In `multiprobe` every port's session stays live while another
        // has the wire, so a shared clock would line-reset its board and a shared reset
        // would reset it.
        Role::Swclk | Role::Nreset => !cfg!(feature = "multiprobe"),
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

/// `pin` is a GPIO the ESP32-S3 has: 0 to 21 and 26 to 48 (22 to 25 don't exist).
const fn exists(pin: u8) -> bool {
    pin <= 21 || (pin >= 26 && pin <= 48)
}

/// `pin` is one of the SPI flash/PSRAM pads (26 to 32).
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

/// No table pin is one the probe needs for something else: the Neopixel, the port
/// button (lines mode only), USB, or the SPI flash/PSRAM (26 to 32).
const fn avoids_reserved() -> bool {
    let mut pin = 26;
    while pin <= 32 {
        if !table_avoids(pin) {
            return false;
        }
        pin += 1;
    }
    table_avoids(PIN_NEOPIXEL)
        && (!cfg!(feature = "multiport-lines") || table_avoids(PIN_PORT_BUTTON))
        && table_avoids(PIN_USB_DM)
        && table_avoids(PIN_USB_DP)
}

/// No table pin is the current monitor's I²C, when the monitor is built in.
const fn avoids_i2c() -> bool {
    !cfg!(feature = "current-monitor") || (table_avoids(PIN_I2C_SCL) && table_avoids(PIN_I2C_SDA))
}

/// `pin`, used for something outside the table, exists and isn't USB or flash.
const fn is_usable(pin: u8) -> bool {
    exists(pin) && !is_flash(pin) && pin != PIN_USB_DM && pin != PIN_USB_DP
}

/// The pins outside the table that this build uses (Neopixel, I²C, port button) each
/// exist, aren't USB or flash, and are distinct from one another.
const fn others_are_free() -> bool {
    let neopixel = cfg!(feature = "neopixel");
    let i2c = cfg!(feature = "current-monitor");
    let button = cfg!(feature = "multiport-lines");
    (!neopixel || is_usable(PIN_NEOPIXEL))
        && (!i2c || (is_usable(PIN_I2C_SCL) && is_usable(PIN_I2C_SDA)))
        && (!i2c || PIN_I2C_SCL != PIN_I2C_SDA)
        && (!(neopixel && i2c) || (PIN_NEOPIXEL != PIN_I2C_SCL && PIN_NEOPIXEL != PIN_I2C_SDA))
        && (!button || is_usable(PIN_PORT_BUTTON))
        && (!(button && neopixel) || PIN_PORT_BUTTON != PIN_NEOPIXEL)
        && (!(button && i2c) || (PIN_PORT_BUTTON != PIN_I2C_SCL && PIN_PORT_BUTTON != PIN_I2C_SDA))
}

/// The LED strip's pin, if the strip is built in (`neopixel`), is on nothing else: not
/// in the table, and none of the pins `avoids_reserved` and `avoids_i2c` keep it off.
#[cfg(feature = "multiport")]
const fn strip_pin_is_free() -> bool {
    let Some(pin) = crate::config::PIN_PORT_LEDS else {
        return true;
    };
    !cfg!(feature = "neopixel")
        || (table_avoids(pin)
            && exists(pin)
            && !is_flash(pin)
            && pin != PIN_NEOPIXEL
            && !(cfg!(feature = "multiport-lines") && pin == PIN_PORT_BUTTON)
            && pin != PIN_USB_DM
            && pin != PIN_USB_DP
            && !(cfg!(feature = "current-monitor") && (pin == PIN_I2C_SCL || pin == PIN_I2C_SDA)))
}

const _: () = assert!(PORT_COUNT > 0, "PORTS is empty");
#[cfg(not(feature = "multiport"))]
const _: () = assert!(
    PORT_COUNT == 1,
    "PORTS has more than one row: more than one port needs `multiport-lines` or `multiprobe`"
);
// `DAP_Vendor5` reports the polled ports as a 32-bit mask.
const _: () = assert!(PORT_COUNT <= 32, "PORTS has more than 32 rows");
const _: () = assert!(
    table_pins_exist(),
    "PORTS uses a GPIO the ESP32-S3 doesn't have (it has 0-21 and 26-48)"
);
const _: () = assert!(
    roles_are_consistent(),
    "PORTS gives a GPIO two roles, or shares an enable pin or a SWDIO or sense pad \
     (or, in multiprobe, a SWCLK or nRESET)"
);
// One bulk IN endpoint per interface, and the OTG controller has 4 besides EP0.
#[cfg(feature = "multiprobe")]
const _: () = assert!(
    PORT_COUNT <= 4,
    "multiprobe has at most 4 ports (USB endpoints)"
);
const _: () = assert!(
    avoids_reserved(),
    "PORTS uses a reserved pin: Neopixel, port button, USB (19, 20) or flash (26-32)"
);
const _: () = assert!(
    avoids_i2c(),
    "PORTS uses the current monitor's I2C pins (PIN_I2C_SCL, PIN_I2C_SDA); the default \
     multiport table needs a build without an INA chip feature (ina219/ina226/ina228)"
);
const _: () = assert!(
    others_are_free(),
    "PIN_NEOPIXEL, PIN_I2C_SCL/SDA or PIN_PORT_BUTTON is a GPIO the ESP32-S3 doesn't have, \
     a reserved one (USB 19, 20 or flash 26-32), or the same as another of them"
);
#[cfg(feature = "multiport")]
const _: () = assert!(
    strip_pin_is_free(),
    "PIN_PORT_LEDS is a PORTS pin, a GPIO the ESP32-S3 doesn't have, or a reserved one: \
     Neopixel, port button, USB, flash (26-32) or the current monitor's I2C"
);
