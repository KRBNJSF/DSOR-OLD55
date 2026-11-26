# Taste

## Communication

- Writes requests in Turkish and expects replies entirely in Turkish; drifts into another language (e.g. Chinese) are called out as a mistake. Confidence: 0.95

## Workflow

- Prefers the agent to carry a multi-stage plan through to completion without pausing for per-stage approval; step in only to ask when a real decision is missing. Confidence: 0.6
- Wants generated/derived artifacts (e.g. catalog JSON) validated against the actual source database rather than taken at face value ("dbden çek verileri"). Confidence: 0.55
- Gives terse, numbered answers to open questions and delegates technical tradeoffs to the agent ("hangisi mantıklıysa" / whichever makes sense) rather than specifying an approach. Confidence: 0.5
- Rejects fixing a bug by patching generated/binary data artifacts (e.g. the static game database `static.db4`) and wants the fix implemented in application code instead, since a later data sync rewrites those files. Confidence: 0.65
