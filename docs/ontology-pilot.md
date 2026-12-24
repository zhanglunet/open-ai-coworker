# Ontology pilot: memory -> Person/Project

This repository is one half of the first federated-ontology pilot; the shared
core lives in [ontology-core](https://github.com/zhanglunet/ontology-core)
(v0.1.0). The `ontology/` directory declares how this repo's team memory
links to core concepts:

- `MemoryEntry` (rule/skill/fact) links to `core:Person` and `core:Project`
  by stable ID (`urn:onto:...`), never by name.
- Corrections supersede; history is kept and probe-able.
- Sensitive-group isolation travels as `core:Permission` / data_scope.
- Capabilities are typed contracts: `recall_memory` (read) and `remember`
  (write, review gate).

## Acceptance lines (fixed before the pilot runs)

1. Link rate reported per relation with denominators
   (about_person linked / should-link, about_project likewise);
   <50% blocks, 50-80% warns.
2. Provenance spot-check: every sampled memory fact traces to evidence.
3. Zero silent errors: unlinked references keep raw `source_ref` and are
   flagged, never fabricated or dropped.
4. Probes in `ontology/probes.json` answered correctly, including
   sensitive-group withholding (count reported, content withheld).
5. Validator from ontology-core passes on `ontology/`.

## Desensitization boundary

Public repo, generic model only: no real names, group IDs, memory contents,
or identity tables. Those live in each deployment's private overlay.
Examples here are fictional (`example-001`).
