"""Optional hardware reset button (Jetson.GPIO).

Wire a momentary button between the pin and GND with an external pull-up to
3.3 V (Jetson header pins have no usable internal pull-up). Hold it for
`reset_hold_seconds` to forget all saved networks and restart setup mode.
Set "reset_button_pin" (BOARD numbering) in /etc/petbotics-wifi/config.json.
"""
import logging
import threading
import time

log = logging.getLogger("pb-wifi")


def start(manager, pin, hold=5.0):
    try:
        import Jetson.GPIO as GPIO
        GPIO.setwarnings(False)
        GPIO.setmode(GPIO.BOARD)
        GPIO.setup(pin, GPIO.IN)
    except Exception as error:  # missing library, wrong pin, no permission
        log.warning("reset button disabled: %s", error)
        return

    def watch():
        pressed_at = None
        while True:
            try:
                if GPIO.input(pin) == GPIO.LOW:
                    if pressed_at is None:
                        pressed_at = time.time()
                    elif time.time() - pressed_at >= hold:
                        log.info("reset button held; clearing saved networks")
                        manager.request_reset()
                        while GPIO.input(pin) == GPIO.LOW:
                            time.sleep(0.2)
                        pressed_at = None
                else:
                    pressed_at = None
            except Exception:
                log.exception("reset button error")
                time.sleep(1)
            time.sleep(0.1)

    threading.Thread(target=watch, name="reset-button", daemon=True).start()
    log.info("reset button active on pin %s (hold %.0fs)", pin, hold)
