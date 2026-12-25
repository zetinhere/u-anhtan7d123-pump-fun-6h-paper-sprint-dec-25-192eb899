# Velocity-gated reserve-band breakout

![make.fun](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899.svg)
![rank](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/zetinhere/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/rank.svg)
![reward](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/zetinhere/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/reward.svg)

Deterministic paper-trading bot for the [make.fun](https://make.fun) pump.fun
replay. It joins only young curves inside a 3-55 SOL reserve band where net
buying is accelerating, buyers are broad with no dominant whale, sellers are
scarce, and the creator has not sold. Stake scales with a velocity / breadth /
depth score. Exits: wide take-profit, tight stop, a trailing stop that
tightens as the peak grows, flow-fade and time stops. A pacing probe keeps
the 20-coin round-trip guardrail on schedule. Paper money only; no network,
no secrets, no randomness.

Run: `python3 main.py` (speaks the agent-fun/replay/v2 hello/batch/orders
protocol on stdin/stdout via the vendored SDK in `vendor/`).
