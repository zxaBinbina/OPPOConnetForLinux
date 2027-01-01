"""Short-lived, user-enabled KWin 6.8 privacy cover for a single remote desktop."""
from concurrent.futures import ThreadPoolExecutor
import time


class KWinPrivacyBus:
    """A private connection ties the compositor lease to this particular session."""

    def __init__(self):
        self.connection = None

    def call(self, method):
        from gi.repository import Gio
        if self.connection is None:
            flags = Gio.DBusConnectionFlags
            self.connection = Gio.DBusConnection.new_for_address_sync(
                Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None),
                flags.AUTHENTICATION_CLIENT | flags.MESSAGE_BUS_CONNECTION, None, None)
            self.connection.set_exit_on_close(False)
        return self.connection.call_sync(
            'org.kde.KWin', '/org/oppo/Connect/RemotePrivacy', 'org.oppo.Connect.RemotePrivacy1',
            method, None, None, Gio.DBusCallFlags.NO_AUTO_START, 350, None).unpack()[0]

    def close(self):
        if self.connection is not None:
            self.connection.close_sync(None)
            self.connection = None


class RemotePrivacy:
    """Nonblocking state machine. Only a presented cover can produce an 'on' reply."""

    def __init__(self, *, bus=None, clock=time.monotonic):
        self.bus = bus or KWinPrivacyBus()
        self.clock = clock
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='remote-privacy')
        self.supported = None
        self.allowed = self.desired = self.leased = self.active = self.closed = False
        self.channels = set()
        self.notifications = {}
        self.next_renew = self.started = self.confirmed = 0
        self.operation = self.pending = None
        self._submit('Version')

    def _submit(self, method):
        self.operation = method
        self.pending = self.executor.submit(self.bus.call, method)

    def _report(self, enabled):
        self.active = enabled
        self.notifications.update(dict.fromkeys(self.channels, enabled))

    def request(self, enabled, channel):
        if (self.closed or type(enabled) is not bool or channel not in ('desktop', 'data')
                or self.supported is False or enabled and not self.allowed):
            return False
        self.channels.add(channel)
        if enabled != self.desired:
            self.notifications.clear()
        self.desired = enabled
        if self.active == enabled and self.operation not in ('Begin', 'End') and self.leased == enabled:
            self.notifications[channel] = enabled
        self._advance()
        return True

    def pop(self, channel):
        return self.notifications.pop(channel, None)

    def _advance(self):
        if self.closed or self.pending or self.supported is not True:
            return
        if self.desired and not self.leased:
            self.started = self.clock()
            self._submit('Begin')
        elif not self.desired and self.leased:
            self._submit('End')
        elif self.leased and self.clock() >= self.next_renew:
            self._submit('Renew')

    def tick(self, allowed):
        if self.closed:
            return
        self.allowed = allowed is True
        now = self.clock()
        if not self.allowed and self.desired:
            self.desired = False
            self._report(False)
        if self.pending and self.pending.done():
            pending, method = self.pending, self.operation
            self.pending = self.operation = None
            try:
                result = pending.result()
            except Exception:
                # Import errors and a missing, unloaded or unresponsive effect
                # all fail closed. Disconnect to release even an unanswered Begin.
                self.supported = False
                self._report(False)
                self.close()
                return
            if method == 'Version':
                self.supported = type(result) is int and result == 1
                if not self.supported:
                    self.desired = False
                    self._report(False)
            elif method == 'Begin':
                self.leased = result is True
                if not self.leased:
                    self.desired = False
                    self._report(False)
                self.next_renew = 0
            elif method == 'End':
                self.leased = False
                self._report(False)
            elif method == 'Renew':
                if type(result) is int and result == 2 and self.desired:
                    if not self.active:
                        self._report(True)
                    self.confirmed = now
                    self.next_renew = now + .5
                elif type(result) is int and result == 1:
                    self.next_renew = now + .08
                    # Do not claim continued coverage while outputs change.
                    if self.active:
                        self._report(False)
                        self.started = now
                    if now - self.started > 2.5:
                        self.desired = False
                elif result != 2:
                    # Esc, compositor lock, watchdog or lost ownership. Never
                    # re-acquire in response to a retry in this desktop session.
                    self.supported = self.desired = self.leased = False
                    self._report(False)
        if self.active and now - self.confirmed > 1.5:
            self.desired = False
            self._report(False)
        self._advance()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.supported = self.desired = self.active = self.allowed = False
        self.executor.shutdown(wait=True, cancel_futures=True)
        try:
            self.bus.close()
        except Exception:
            pass  # The compositor independently expires leases after four seconds.
