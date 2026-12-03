"""Customer wallets: transfers between wallets with a platform fee (integer cents)."""
import threading
import time


class InsufficientFunds(Exception):
    pass


class Wallet:
    def __init__(self, name, balance):
        self.name = name
        self.balance = balance
        self.lock = threading.Lock()


class Ledger:
    """
    transfer(src, dst, amount) moves `amount` cents and charges `fee_rate` of it
    to the sender. Transfers may run concurrently in any direction; money is
    never created or lost, and every fee ends up in `fees_collected`.
    """

    def __init__(self, balances, fee_rate=0.01, audit_delay=0.005):
        self._wallets = {name: Wallet(name, cents) for name, cents in balances.items()}
        self.fee_rate = fee_rate
        self.fees_collected = 0
        self._audit_delay = audit_delay

    def balance(self, name):
        return self._wallets[name].balance

    def _audit(self, event, **data):
        """Write to the external audit log (simulated network call)."""
        time.sleep(self._audit_delay)

    def transfer(self, src, dst, amount):
        if src == dst:
            raise ValueError("cannot transfer to the same wallet")
        sender, receiver = self._wallets[src], self._wallets[dst]
        fee = int(amount * self.fee_rate)
        with sender.lock:
            self._audit("transfer_started", src=src, dst=dst, amount=amount)
            with receiver.lock:
                if sender.balance < amount + fee:
                    raise InsufficientFunds(src)
                sender.balance -= amount + fee
                receiver.balance += amount
        self._collect_fee(fee)
        return fee

    def _collect_fee(self, fee):
        collected = self.fees_collected
        self._audit("fee_collected", fee=fee)
        self.fees_collected = collected + fee
