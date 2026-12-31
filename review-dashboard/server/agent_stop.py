"""The owner's Stop for one Queue item, against the answer of the agent working on it.

Drafts and statement sessions each keep an `AgentStops` under their own mutex. Whichever
takes that mutex first wins: a Stop ends the run, or the accepted answer refuses the Stop."""

import agent

SAVING = "Too late to stop. It is being saved."
FINISHED = "Too late to stop. The agent has finished."
NOT_WORKING = "The agent isn’t working on this item now."
RESTARTED = "The agent started again on this item. Press Stop again to stop it now."


class AgentRun:
    """One item's agent work, and the cancel signal its processes watch."""

    def __init__(self, attempt, mutex, *signals):
        self.attempt, self.mutex, self.signals = attempt, mutex, signals
        self.stopping, self.settled = False, None

    def is_set(self):
        return self.stopping or any(signal.is_set() for signal in self.signals)

    def begin(self, record):
        """Before each try: a Stop since the last one wins, and Stop is possible again."""
        with self.mutex:
            if self.stopping:
                raise agent.stopped(record)
            self.settled = None

    def settle(self, reason):
        """The try is over: True if Stop came first, else later Stops get this reason."""
        with self.mutex:
            if not self.stopping:
                self.settled = reason
            return self.stopping

    def accept(self, record, reason):
        if self.settle(reason):
            raise agent.stopped(record)


class AgentStops:
    def __init__(self, changed):
        """`changed` is the condition of the store's mutex; a waiting Stop listens to it."""
        self.mutex, self.runs = changed, {}

    def open(self, identity, attempt, *signals):
        with self.mutex:
            run = self.runs.get(identity)
            if run is None or run.attempt != attempt:
                run = self.runs[identity] = AgentRun(attempt, self.mutex, *signals)
            return run

    def close(self, identity):
        with self.mutex:
            self.runs.pop(identity, None)
            self.mutex.notify_all()

    def stopping(self, identity):
        run = self.runs.get(identity)
        return bool(run and run.stopping)

    def request(self, identity, attempt):
        with self.mutex:
            run = self.runs.get(identity)
            if run is None:
                raise ValueError(NOT_WORKING)
            if run.attempt != attempt:
                raise ValueError(RESTARTED)
            if run.settled:
                raise ValueError(run.settled)
            run.stopping = True
