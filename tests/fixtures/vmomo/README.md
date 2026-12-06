# Vmomo regression fixture provenance

These JSONL files project selected, already redacted Telegram message samples
from the Music Manager P0.2, P1 and P2 protocol discovery reports. They preserve
message aliases, edit timestamps, candidate text, entities, keyboard layout,
callback aliases and document descriptors. The replay substitutes callback
aliases for the original bytes and assigns local numeric IDs. Its simulated
delivery timings and ACKs are test controls, except where a test deliberately
replays the observed ordering. Tests named `synthetic` create edge cases that
the discovery reports did not observe.
