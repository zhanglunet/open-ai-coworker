# Ontology pilot: memory -> Person/Project

This repository is one half of the first federated-ontology pilot; the shared
core lives in [ontology-core](https://github.com/zhanglunet/ontology-core)
(v0.2.0). The `ontology/` directory declares how this repo's team memory
links to core concepts:

- `MemoryEntry` (rule/skill/fact) links to `core:Person` and `core:Project`
  by stable ID (`urn:onto:...`), never by name.
- Corrections supersede; history is kept and probe-able.
- Sensitive-group isolation travels as `core:Permission` / data_scope.
- Capabilities are typed contracts: `recall_memory` (read) and `remember`
  (write, review gate).

## Implementation status

Field-level linking is implemented in `src/open_ai_coworker/memory.py`
(no longer simulated by an acceptance script):

- Entries carry `about_person` / `about_project` stable IDs
  (`urn:onto:<namespace>:Person:<id>` / `...:Project:<id>`, validated on
  write), plus the raw reference text (`about_person_ref` /
  `about_project_ref`) it was resolved from. Entries written before these
  fields existed load as unlinked; nothing is dropped or rewritten.
- Identity resolution happens **at write time**: a raw reference (full name,
  abbreviation, email) is resolved through the alias table
  (`ontology/aliases.json` format; the real table lives in the private
  overlay) and both the ID and the raw text are stored. Unresolvable
  references keep their raw text with `*_unresolved: true` — flagged,
  never guessed, never dropped. An alias table that maps one spelling
  (ignoring case and extra spaces) to two IDs is rejected with an error
  instead of letting the last one win. Write-time resolution means recall is a
  plain ID match and link quality is visible the moment memory is written.
- Corrections inherit the links unless explicitly re-linked; the old entry
  keeps its own links and stays in the chain.
- `MemoryStore.recall(about_person=... / about_project=...)` answers the
  probes: active entries only by default, history on request; with a
  target group + permission policy, sensitive-group entries are withheld
  and reported as a count, content not exposed (same isolation rule as
  `list_for_group`). Older versions follow the group a later correction
  assigned. Group and policy must be passed together.
- `MemoryStore.history(id_or_urn)` returns the full supersedes chain,
  oldest to newest. `MemoryStore.link_rate()` reports linked/should-link
  with denominators per relation.
- CLI: `memory add --about-person/--about-project` (ID or raw spelling),
  `memory list --about-person/--about-project/--history`.

The alias table can be exported from ontology-core's identity registry (see
below). It has only been tried with fictional data. No live cross-repo query against
ontology-core; the link is by shared ID convention and the `ontology/`
manifest, validated by the probes in `tests/test_ontology_memory.py`.

## Acceptance lines (fixed before the pilot runs)

1. Link rate reported per relation with denominators
   (about_person linked / should-link, about_project likewise);
   <50% blocks, 50-80% warns.
2. Provenance spot-check: every sampled memory fact traces to evidence.
3. Zero silent errors: unlinked references keep their raw text
   (`about_person_ref` / `about_project_ref`) and are flagged, never fabricated or dropped.
4. Probes in `ontology/probes.json` answered correctly, including
   sensitive-group withholding (count reported, content withheld).
5. Validator from ontology-core passes on `ontology/`.

## Using the identity registry

The registry (format: ontology-core `spec/identity.md`) lists every name and
account of a person or project under one stable ID. It lives in a private
repository. On the deployment machine, check it and export the alias table
into the data directory, which is not committed:

```bash
python3 <ontology-core>/tools/identity.py check <private>/identity.json &&
python3 <ontology-core>/tools/identity.py aliases <private>/identity.json \
  --type Person --type Project > /tmp/aliases.json &&
mv /tmp/aliases.json .coworker/aliases.json
```

- Repeat this after every registry change, then restart `serve-webhook` if
  the file is new. Without the file, the fictional `ontology/aliases.json`
  applies and real names stay unresolved.
- A name shared by two people is not exported. A memory that uses it keeps the
  raw text and is flagged unresolved.
- After a merge, `memory list --about-person` finds entries under the old and
  the new ID; stored entries are not rewritten. After a split nothing is
  guessed: entries keep the old ID and are found only by it, until a person
  corrects them.

## Checking real memory data

`ontology/mappings.json` tells ontology-core's cross-examiner which columns of
`memory.json` hold the ID, evidence, time and data_scope. Run it on the
deployment machine, on a folder that holds only a copy of the memory file:

```bash
mkdir /tmp/memory-check
cp .coworker/memory.json /tmp/memory-check/
python3 <ontology-core>/tools/cross_examine.py /tmp/memory-check --ontology ontology
rm -r /tmp/memory-check
```

The output can quote group members' names and IDs, so keep it off this public
repository; share only counts and check names. Every stored field is declared
in `ontology/model.json`, so a `column_unchecked` warning means the file holds
a field this version does not know. Person and project references
are reported as unverified until an identity list is mapped as `core:Person` /
`core:Project`.

## Running the acceptance probes

CI uses ontology-core's ready-made GitHub check. It validates `ontology/`, then
checks and runs the three questions in `ontology/probes.json` over
`tests/fixtures/ontology_memory/memory.json`, a fictional sample that a unit
test keeps identical to what `MemoryStore` writes. To run the questions locally:

```bash
python3 <ontology-core>/tools/accept.py tests/fixtures/ontology_memory --ontology ontology
```

The gate reads the stored data only. That other groups never see sensitive
content is runtime behaviour, covered by `tests/test_ontology_memory.py`.

The public answers do not fit real memory. On the deployment machine, write
questions and answers about real entries in a private file, in the same format,
and run the gate on a folder that holds only a copy of `memory.json` (as above):

```bash
python3 <ontology-core>/tools/accept.py /tmp/memory-check --ontology ontology --probes <private>/probes.json
```

## Upgrading ontology-core

CI uses v0.7.0. The files here are written for core 0.2.0, so the commands
above work with any copy from v0.2.0 on; an older copy refuses this directory.
In an existing clone, run `git fetch --tags && git checkout v0.7.0`.

To move to a newer version, read ontology-core's `CHANGELOG.md`, change the
commit pinned in `.github/workflows/ci.yml`, run the checks and update the
versions in this document. Raise `core_version` in `ontology/manifest.json`
only when the files start to use something the new version added.

## Desensitization boundary

Public repo, generic model only: no real names, group IDs, memory contents,
or identity tables. Those live in each deployment's private overlay.
Examples here are fictional (`example-001`).
