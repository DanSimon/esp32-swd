//! "Reboot into firmware-update mode" support: sets a persistent RTC flag and
//! resets, so the next boot can detect the request and hand off to the bootloader.
//! A panic takes the same path, and a hang trips a watchdog whose reset does too,
//! so a crashing or hung firmware stays flashable over USB.

use core::ptr::{addr_of_mut, read_volatile, write_volatile};
use core::sync::atomic::{AtomicBool, Ordering, fence};

use esp_hal::peripherals;
use esp_hal::ram;
use esp_hal::rtc_cntl::{Rtc, SocResetReason};
use esp_hal::system::reset_reason;
use esp_hal::timer::timg::Wdt;

/// Set to `MAGIC` to ask the next boot for update mode. In RTC fast memory, which
/// a software reset keeps; only ever accessed volatile, since the write that
/// matters is the last thing before a reset.
#[ram(unstable(rtc_fast, persistent))]
static mut BOOT_FLAG: u32 = 0;

/// `BOOT_FLAG` value requesting update mode (anything else is a normal boot).
const MAGIC: u32 = 0xB007_10AD;

/// This boot is in update mode (set as soon as `check_and_clear` finds the flag).
static UPDATE_MODE: AtomicBool = AtomicBool::new(false);

/// Read `BOOT_FLAG`.
fn flag() -> u32 {
    // SAFETY: a plain aligned word; single-core access, never through a reference.
    unsafe { read_volatile(addr_of_mut!(BOOT_FLAG)) }
}

/// Write `BOOT_FLAG`, ordered before anything that follows (such as a reset).
fn set_flag(value: u32) {
    // SAFETY: as in `flag`.
    unsafe { write_volatile(addr_of_mut!(BOOT_FLAG), value) };
    fence(Ordering::SeqCst);
}

/// Ask for update mode and reset into it.
pub fn set_and_reset() -> ! {
    set_flag(MAGIC);
    esp_hal::system::software_reset()
}

/// Whether this boot is for update mode: asked for through `BOOT_FLAG`, or after a
/// hang tripped the watchdog. Clears the request, so the boot after it is a normal one.
pub fn check_and_clear() -> bool {
    if flag() == MAGIC || reset_reason() == Some(SocResetReason::CoreMwdt1) {
        UPDATE_MODE.store(true, Ordering::SeqCst);
        set_flag(0);
        true
    } else {
        false
    }
}

/// How long the executor may go without running before the watchdog resets the
/// chip. One CMSIS-DAP command runs without an await. A transfer that exhausts
/// 65535 WAIT retries ends its packet, so the worst such packet is a posted AP read
/// that WAITs through all its retries before its OK, then an RDBUFF that exhausts
/// them: 2 × 65536 attempts at 15.4 µs each (measured at the default 2 MHz) is
/// about 2.0 s, longer with a slower `SWD_DEFAULT_FREQ_HZ`. `DAP_SWJ_Pins` waits at
/// most 3 s. Not covered: a packet whose transfers each WAIT for most of a second
/// and then succeed, which would need a target that stalls the bus that long, again
/// and again.
#[cfg(probe)]
const WATCHDOG_TIMEOUT: esp_hal::time::Duration = esp_hal::time::Duration::from_secs(5);

/// How often the feeder runs; well inside `WATCHDOG_TIMEOUT`, so only a stalled
/// executor lets it expire.
#[cfg(probe)]
const FEED_PERIOD: embassy_time::Duration = embassy_time::Duration::from_secs(1);

/// Arm TIMG1's watchdog to reset the system if it isn't fed within
/// `WATCHDOG_TIMEOUT`. Its reset reason, `CoreMwdt1`, is its alone (the ROM's
/// watchdog is TIMG0's, the bootloader's the RTC watchdog), so `check_and_clear`
/// can tell a hang from any other reset. Update mode never arms it, so a hang there
/// stays on the USB-Serial-JTAG device rather than looping.
#[cfg(probe)]
pub fn arm_watchdog(timg1: peripherals::TIMG1<'static>) -> Wdt<peripherals::TIMG1<'static>> {
    use esp_hal::timer::timg::{MwdtStage, TimerGroup};

    let mut wdt = TimerGroup::new(timg1).wdt;
    wdt.set_timeout(MwdtStage::Stage0, WATCHDOG_TIMEOUT);
    wdt.enable();
    wdt.feed();
    wdt
}

/// Feed the watchdog forever. It shares the one executor with every other task, so
/// anything that spins without awaiting starves it and lets the watchdog fire.
#[cfg(probe)]
pub async fn feed_watchdog(mut wdt: Wdt<peripherals::TIMG1<'static>>) -> ! {
    loop {
        wdt.feed();
        embassy_time::Timer::after(FEED_PERIOD).await;
    }
}

/// Hand the USB PHY from the OTG controller (the CMSIS-DAP device) to the
/// USB-Serial-JTAG device, which `espflash` talks to.
pub fn select_serial_jtag_phy() {
    peripherals::LPWR::regs().usb_conf().modify(|_, w| {
        w.sw_hw_usb_phy_sel().clear_bit();
        w.sw_usb_phy_sel().clear_bit()
    });
}

/// Stop every watchdog. A panic before `esp_hal::init` finds the RTC watchdog
/// the bootloader armed still running, and it would reset the chip out of
/// `on_panic`'s spin every few seconds.
fn disable_watchdogs() {
    // SAFETY: only called on the panic path, which never returns, so no other
    // owner of these peripherals runs again.
    let mut rtc = Rtc::new(unsafe { peripherals::LPWR::steal() });
    rtc.rwdt.disable();
    rtc.swd.disable();
    Wdt::<peripherals::TIMG0<'static>>::new().disable();
    Wdt::<peripherals::TIMG1<'static>>::new().disable();
}

/// Panic path: reboot into update mode, so the probe stays flashable with no
/// BOOT button. It reboots only once per panic: if this boot is already in update
/// mode, or was asked for it and panicked before getting there, another reset
/// would only repeat the panic, so it stops the watchdogs, puts the
/// USB-Serial-JTAG device on the PHY itself and spins. That device is hardware,
/// so `espflash` can still reset and flash the chip, and the boot after that is a
/// normal one.
pub fn on_panic() -> ! {
    if !UPDATE_MODE.load(Ordering::SeqCst) && flag() != MAGIC {
        set_and_reset();
    }
    set_flag(0);
    disable_watchdogs();
    select_serial_jtag_phy();
    loop {
        core::hint::spin_loop();
    }
}
