# Merge model

The merge model is designed to be deterministic and reviewable.

```mermaid
flowchart LR
  I["image.yaml"] --> M["merge"]
  A1["by-first-axis/value.yaml"] --> M
  A2["by-later-axis/value.yaml"] --> M
  M --> R["rendered IC config"]
```

## Precedence is axis declaration order

Fragments apply in the order axes are declared in `matrix:`. A later axis wins later `$set` conflicts and appends later to lists.

```yaml
matrix:
  edition: [lite, pro]
  channel: [stable, edge]
```

Here `by-edition/...` applies before `by-channel/...`. This is intentional: adding a directory or changing alphabetical order cannot silently change precedence. Authors control precedence where they declare the axes.

A fragment can target a **combination** of axes (`by-edition+arch/pro+arm64.yaml`, a conjunction) or
**several values of one axis** (`by-channel/stable+edge.yaml`, a disjunction). Its optional inline
`match:` further restricts the path match with nested `all`/`any`/`not` predicates; it does not
alter precedence. Composite fragments sort after single-axis ones, while a narrower single-value
fragment wins over a broader disjunction on the same axis. `tailor explain <image> --cell <slug>`
prints the applicable order; see [Fragments](../reference/image-yaml.md#fragments) and
[Field-specific merging](../reference/directives.md#field-specific-merging).

## Recursive scope order

Nesting does not grant automatic priority. Finish each declared axis's selected
branch before moving to the next axis:

```yaml
matrix:
  type:
    - container
    - kata:
        runtime: [qemu, openvmm]
        mode: [normal, debug]
  arch: [amd64, arm64]
```

For kata/qemu/debug/arm64, the matching layers apply as follows:

1. `image.yaml`
2. `by-type/kata.yaml`
3. `by-type/kata/by-runtime/qemu.yaml`
4. `by-type/kata/by-mode/debug.yaml`
5. `by-type/kata/by-runtime+mode/qemu+debug.yaml`
6. `by-arch/arm64.yaml`
7. Root feature fragments, if enabled
8. `by-type+arch/kata+arm64.yaml`

Each scope finishes its axes and their children, then features, then composites.
A later root axis can therefore change a field set by an earlier child
composite. Inherited parent guards do not increase local composite arity.
Moving `arch` before `type` moves its fragments before the complete kata block;
it also changes slug and canonical composite-path order.

## Fragment sort order within a scope

Local fragments retain these sort keys. A selected branch's children are
inserted after that axis's local fragments:

1. **Arity** — how many axes the fragment constrains. A single-axis fragment
   (`by-edition/pro.yaml`) applies before a multi-axis one (`by-edition+arch/pro+arm64.yaml`), so the
   more specific composite wins.
2. **Axis declaration order** — among fragments of equal arity, the axis declared earlier in `matrix:`
   applies first. Feature fragments follow matrix-axis fragments of equal arity.
3. **Breadth** — a broader disjunction (`by-channel/stable+edge.yaml`) applies before a narrower
   single value (`by-channel/edge.yaml`) on the same axis, so the single value wins.

### Worked example

```yaml
matrix:
  edition: [lite, pro]
  channel: [stable, edge]
```

For the cell `edition=pro, channel=edge`, these fragments merge in this order (each may override the
previous):

1. `image.yaml` (the base)
2. `by-edition/pro.yaml` (arity 1, first-declared axis)
3. `by-channel/stable+edge.yaml` (arity 1, later axis, broad)
4. `by-channel/edge.yaml` (arity 1, later axis, narrow — beats the disjunction above)
5. `by-edition+channel/pro+edge.yaml` (arity 2 — most specific, wins last)

## Maps, lists, and scalars

- Maps deep-merge.
- Lists append by default; `$prepend`/`$append` add to either end and `$replace`/`$remove` rewrite or trim.
- Differing scalar assignments conflict unless the later assignment uses `$set`.
- Set a key's value to the bare token `$unset` to remove the inherited key entirely.

These rules apply to merged `config`, `base`, and `outputs`; `params` conflict on different
values, `rpmSources`/`extraParams` concatenate, and `skip` is last-wins. See
[Field-specific merging](../reference/directives.md#field-specific-merging) for the exact surface.

## Why no IC-aware merge?

tailor does not know that an IC list contains packages, partitions, filesystems, or services. It does not merge list items by `id` or deduplicate packages. If a structured list must change, own the whole list in the fragment or use `$replace`.

That keeps tailor a thin wrapper over Image Customizer rather than a second IC schema implementation.
