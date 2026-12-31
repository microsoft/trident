//! Dependency-safe coordinate groups and bounded, verified work-order encodings.

use std::{
    cmp::Reverse,
    collections::{BTreeMap, BTreeSet, BinaryHeap},
    num::NonZeroUsize,
    sync::Arc,
};

use serde::Serialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use tailor_config::{ConfigError, WorkOrder};

use crate::{
    BuildSchedule, Cell, CoreError, DependencyEdge, Selector, Target, orchestrator, schedule,
};

const JOB_HASH_LEN: usize = 16;
pub(super) const MAX_LEG_KEY_LEN: usize = 100;
const LEG_KEY_LEAD: char = 'g';

/// One job owns whole components and requests only their roots, not implicit producers.
#[derive(Debug, Clone)]
pub struct WorkOrderJob {
    key: String,
    work_order: WorkOrder,
    images: Vec<String>,
    cell_count: usize,
}

impl WorkOrderJob {
    pub fn key(&self) -> &str {
        &self.key
    }

    pub fn work_order(&self) -> &WorkOrder {
        &self.work_order
    }

    pub fn images(&self) -> &[String] {
        &self.images
    }

    pub fn cell_count(&self) -> usize {
        self.cell_count
    }
}

#[derive(Debug, Default)]
struct Component {
    images: BTreeSet<String>,
    requested: BTreeSet<String>,
    scheduled: BTreeSet<String>,
}

impl Component {
    fn extend(&mut self, other: Self) {
        self.images.extend(other.images);
        self.requested.extend(other.requested);
        self.scheduled.extend(other.scheduled);
    }
}

pub fn work_order_jobs(
    plan: &BuildSchedule,
    members: &[Arc<Target>],
    max_jobs: Option<NonZeroUsize>,
) -> Result<Vec<WorkOrderJob>, CoreError> {
    let components = components(plan)?;
    if components.is_empty() {
        return Err(invalid("cannot generate an empty job matrix"));
    }
    let packed = pack(components, max_jobs);
    let cells_by_slug: BTreeMap<&str, &Cell> = plan
        .cells()
        .iter()
        .map(|cell| (cell.slug.as_ref(), cell))
        .collect();
    let mut used = BTreeSet::new();
    let mut jobs = Vec::new();
    for component in packed {
        let images: Vec<String> = component.images.iter().cloned().collect();
        let key = job_key(&images, &component.scheduled)?;
        check_key(&key, &mut used)?;
        let work_order = encode(&component, &cells_by_slug, members)?;
        jobs.push(WorkOrderJob {
            key,
            work_order,
            images,
            cell_count: component.scheduled.len(),
        });
    }
    jobs.sort_by(|a, b| a.key.cmp(&b.key));
    Ok(jobs)
}

fn components(plan: &BuildSchedule) -> Result<Vec<Component>, CoreError> {
    let cell_images: BTreeMap<&str, &str> = plan
        .cells()
        .iter()
        .map(|cell| (cell.slug.as_ref(), cell.target.name()))
        .collect();
    let mut graph: BTreeMap<&str, BTreeSet<&str>> = BTreeMap::new();
    let mut by_image: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
    let mut coordinates = BTreeMap::new();
    for cell in plan.cells() {
        let slug = cell.slug.as_ref();
        graph.entry(slug).or_default();
        by_image.entry(cell.target.name()).or_default().push(slug);
        // Formats at one coordinate may write the same manifest or other sidecar files.
        if let Some(previous) =
            coordinates.insert((cell.target.name(), &cell.axes, cell.arch), slug)
        {
            connect(&mut graph, previous, slug)?;
        }
    }
    for edge in plan.edges() {
        match edge {
            DependencyEdge::Base { from_cell, to_cell }
            | DependencyEdge::Input {
                from_cell, to_cell, ..
            } => connect(&mut graph, from_cell, to_cell)?,
            DependencyEdge::DependsOn {
                from_image,
                to_image,
            } => {
                let from = by_image
                    .get(from_image.as_str())
                    .ok_or_else(|| invalid("edge names an unscheduled image"))?;
                let to = by_image
                    .get(to_image.as_str())
                    .ok_or_else(|| invalid("edge names an unscheduled image"))?;
                // An image-wide barrier joins all cells without a quadratic edge product.
                for slug in from.iter().chain(to) {
                    connect(&mut graph, from[0], slug)?;
                }
            }
        }
    }
    let mut unseen: BTreeSet<&str> = graph.keys().copied().collect();
    let mut output = Vec::new();
    while let Some(first) = unseen.first().copied() {
        let mut scheduled = BTreeSet::new();
        let mut stack = vec![first];
        while let Some(slug) = stack.pop() {
            if !unseen.remove(slug) {
                continue;
            }
            stack.extend(graph.get(slug).into_iter().flatten().copied());
            scheduled.insert(slug.to_owned());
        }
        let images = scheduled
            .iter()
            .map(|slug| cell_images[slug.as_str()].to_owned())
            .collect();
        let requested = scheduled.intersection(plan.requested()).cloned().collect();
        output.push(Component {
            images,
            requested,
            scheduled,
        });
    }
    Ok(output)
}

fn connect<'a>(
    graph: &mut BTreeMap<&'a str, BTreeSet<&'a str>>,
    from: &'a str,
    to: &'a str,
) -> Result<(), CoreError> {
    for (source, target) in [(from, to), (to, from)] {
        graph
            .get_mut(source)
            .ok_or_else(|| invalid("edge names an unscheduled cell"))?
            .insert(target);
    }
    Ok(())
}

fn pack(mut components: Vec<Component>, cap: Option<NonZeroUsize>) -> Vec<Component> {
    let count = cap.map_or(components.len(), NonZeroUsize::get);
    if count >= components.len() {
        return components;
    }
    components.sort_by(|a, b| {
        b.scheduled
            .len()
            .cmp(&a.scheduled.len())
            .then_with(|| a.images.cmp(&b.images))
            .then_with(|| a.scheduled.cmp(&b.scheduled))
    });
    let mut jobs: Vec<Component> = (0..count).map(|_| Component::default()).collect();
    let mut loads: BinaryHeap<Reverse<(usize, usize)>> =
        (0..count).map(|index| Reverse((0, index))).collect();
    for component in components {
        let Reverse((load, index)) = loads
            .pop()
            .expect("invariant: a positive job cap provides a heap entry");
        let weight = component.scheduled.len();
        jobs[index].extend(component);
        loads.push(Reverse((load + weight, index)));
    }
    jobs
}

pub(super) fn sanitize_leg_key(slug: &str) -> String {
    let mut key: String = slug
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '_' {
                c
            } else {
                '_'
            }
        })
        .collect();
    if !key.chars().next().is_some_and(|c| c.is_ascii_alphabetic()) {
        key.insert(0, LEG_KEY_LEAD);
    }
    truncate(&key, MAX_LEG_KEY_LEN)
}

pub(super) fn truncate(value: &str, max: usize) -> String {
    value.chars().take(max).collect()
}

fn job_key(images: &[String], scheduled: &BTreeSet<String>) -> Result<String, CoreError> {
    let digest = Sha256::digest(serialize(&(images, scheduled))?.as_bytes());
    let suffix = &hex::encode(digest)[..JOB_HASH_LEN];
    let prefix = sanitize_leg_key(&images.join("_"));
    let prefix = truncate(&prefix, MAX_LEG_KEY_LEN - JOB_HASH_LEN - 1);
    Ok(format!("{prefix}_{suffix}"))
}

fn check_key(key: &str, used: &mut BTreeSet<String>) -> Result<(), CoreError> {
    if !used.insert(key.to_owned()) {
        return Err(CoreError::WorkOrderJobCollision {
            key: key.to_owned(),
        });
    }
    Ok(())
}

fn encode(
    component: &Component,
    cells_by_slug: &BTreeMap<&str, &Cell>,
    members: &[Arc<Target>],
) -> Result<WorkOrder, CoreError> {
    let mut per_image: BTreeMap<String, Vec<&Cell>> = BTreeMap::new();
    for slug in &component.requested {
        let cell = cells_by_slug
            .get(slug.as_str())
            .ok_or_else(|| invalid("requested root is missing"))?;
        per_image
            .entry(cell.target.name().to_owned())
            .or_default()
            .push(cell);
    }
    let mut inventory = BTreeMap::new();
    for name in per_image.keys() {
        let target = members
            .iter()
            .find(|target| target.name() == name)
            .ok_or_else(|| invalid("requested image is not a workspace member"))?;
        inventory.insert(name.clone(), orchestrator::cells(target)?);
    }
    let names: Vec<String> = per_image.keys().cloned().collect();
    let requested: Vec<String> = component.requested.iter().cloned().collect();
    let mut candidates = vec![
        json!({"schemaVersion": 1, "cells": requested}),
        json!({"schemaVersion": 1, "slugs": requested}),
        json!({"schemaVersion": 1, "images": names}),
    ];
    let all_roots: Vec<&Cell> = per_image.values().flatten().copied().collect();
    let common = bounding_filter(&all_roots);
    let shared = common
        .iter()
        .filter(|(axis, _)| {
            per_image
                .values()
                .all(|cells| cells.iter().all(|cell| cell.axes.contains_key(*axis)))
        })
        .map(|(axis, values)| (axis.clone(), values.clone()))
        .collect::<Filter>();
    candidates.push(order_from_slices(vec![slice(&names, &shared)], &[]));
    let shared_reduced = shared
        .into_iter()
        .filter(|(axis, values)| {
            inventory
                .values()
                .any(|cells| domain(cells, axis) != *values)
        })
        .collect();
    candidates.push(order_from_slices(vec![slice(&names, &shared_reduced)], &[]));

    let mut full = Vec::new();
    let mut reduced = Vec::new();
    let mut additive = Vec::new();
    let mut whole = Vec::new();
    let mut exceptions = BTreeSet::new();
    let mut whole_exceptions = BTreeSet::new();
    for (image, cells) in &per_image {
        let all = &inventory[image];
        let expected: BTreeSet<String> = cells.iter().map(|cell| cell.slug.to_string()).collect();
        let filter = bounding_filter(cells);
        let narrow: Filter = filter
            .iter()
            .filter(|(axis, values)| domain(all, axis) != **values)
            .map(|(axis, values)| (axis.clone(), values.clone()))
            .collect();
        full.push((image.clone(), filter));
        reduced.push((image.clone(), narrow));

        let enabled = select_slice(all, &Filter::new());
        let enabled_slugs = cell_slugs(&enabled);
        if !enabled_slugs.is_empty() && enabled_slugs.is_subset(&expected) {
            whole.push(image.clone());
            whole_exceptions.extend(expected.difference(&enabled_slugs).cloned());
        } else {
            whole_exceptions.extend(expected.iter().cloned());
        }
        if let Some((filter, selected)) = subset_slice(all, cells, &expected)? {
            additive.push((image.clone(), filter));
            exceptions.extend(expected.difference(&selected).cloned());
        } else {
            exceptions.extend(expected);
        }
    }
    candidates.push(order_from_slices(group_slices(full), &[]));
    candidates.push(order_from_slices(group_slices(reduced), &[]));
    if !additive.is_empty() {
        candidates.push(order_from_slices(
            group_slices(additive),
            &exceptions.into_iter().collect::<Vec<_>>(),
        ));
    }
    if !whole.is_empty() {
        candidates.push(order_from_slices(
            vec![slice(&whole, &Filter::new())],
            &whole_exceptions.into_iter().collect::<Vec<_>>(),
        ));
    }

    let mut best: Option<(usize, String, WorkOrder)> = None;
    let identities = |slugs: &BTreeSet<String>| {
        slugs
            .iter()
            .map(|slug| {
                let cell = cells_by_slug
                    .get(slug.as_str())
                    .ok_or_else(|| invalid("job names an unknown scheduled cell"))?;
                Ok((cell.target.name().to_owned(), slug.clone()))
            })
            .collect::<Result<BTreeSet<_>, CoreError>>()
    };
    let requested_identities = identities(&component.requested)?;
    let scheduled_identities = identities(&component.scheduled)?;
    for candidate in candidates {
        // Strict filters cannot represent every otherwise valid image matrix.
        let candidate = match WorkOrder::parse(&serialize(&candidate)?) {
            Ok(candidate) => candidate,
            Err(ConfigError::WorkOrder { .. }) => continue,
            Err(error) => return Err(error.into()),
        };
        let Ok(selected) = schedule::select_work_order(&candidate, members) else {
            continue;
        };
        if cell_identities(&selected) != requested_identities {
            continue;
        }
        let verified = schedule::schedule(&selected, members)?;
        if verified.requested() != &component.requested
            || cell_identities(verified.cells()) != scheduled_identities
        {
            continue;
        }
        let serialized = serialize(&candidate)?;
        // ADO nests the order in a JSON string: account for its escaping, not just inner bytes.
        let cost = serialize(&serialized)?.len();
        if best
            .as_ref()
            .is_none_or(|(length, text, _)| (cost, &serialized) < (*length, text))
        {
            best = Some((cost, serialized, candidate));
        }
    }
    best.map(|(_, _, order)| order)
        .ok_or_else(|| invalid("no generated encoding reproduces the job"))
}

type Filter = BTreeMap<String, Vec<String>>;

fn bounding_filter(cells: &[&Cell]) -> Filter {
    let mut values: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    for cell in cells {
        for (axis, value) in &cell.axes {
            values
                .entry(axis.clone())
                .or_default()
                .insert(value.clone());
        }
    }
    values
        .into_iter()
        .map(|(axis, values)| (axis, values.into_iter().collect()))
        .collect()
}

fn domain(cells: &[Cell], axis: &str) -> Vec<String> {
    cells
        .iter()
        .filter_map(|cell| cell.axes.get(axis).cloned())
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect()
}

fn select_slice(cells: &[Cell], filter: &Filter) -> Vec<Cell> {
    let selector = Selector::from_axes(filter);
    orchestrator::drop_skipped(
        cells
            .iter()
            .filter(|cell| selector.matches(cell))
            .cloned()
            .collect(),
        &selector,
    )
}

fn cell_slugs(cells: &[Cell]) -> BTreeSet<String> {
    cells.iter().map(|cell| cell.slug.to_string()).collect()
}

fn cell_identities(cells: &[Cell]) -> BTreeSet<(String, String)> {
    cells
        .iter()
        .map(|cell| (cell.target.name().to_owned(), cell.slug.to_string()))
        .collect()
}

fn subset_slice(
    all: &[Cell],
    roots: &[&Cell],
    expected: &BTreeSet<String>,
) -> Result<Option<(Filter, BTreeSet<String>)>, CoreError> {
    // Linear bounded alternatives: whole image, bounding rectangle and single coordinates.
    // This is deliberately not a search over combinations of arbitrary sub-cubes.
    let bounds = bounding_filter(roots);
    let mut filters = vec![Filter::new(), bounds.clone()];
    for (axis, values) in bounds {
        for value in values {
            filters.push(BTreeMap::from([(axis.clone(), vec![value])]));
        }
    }
    let mut best: Option<(usize, usize, String, Filter, BTreeSet<String>)> = None;
    for filter in filters {
        let selected = cell_slugs(&select_slice(all, &filter));
        if selected.is_empty() || !selected.is_subset(expected) {
            continue;
        }
        let text = serialize(&filter)?;
        let rank = (Reverse(selected.len()), text.len(), &text);
        if best
            .as_ref()
            .is_none_or(|(count, cost, previous, _, _)| rank < (Reverse(*count), *cost, previous))
        {
            best = Some((selected.len(), text.len(), text, filter, selected));
        }
    }
    Ok(best.map(|(_, _, _, filter, selected)| (filter, selected)))
}

fn slice(images: &[String], filter: &Filter) -> Value {
    if filter.is_empty() {
        json!({"images": images})
    } else {
        json!({"images": images, "select": filter})
    }
}

fn group_slices(slices: Vec<(String, Filter)>) -> Vec<Value> {
    let mut groups: BTreeMap<Filter, Vec<String>> = BTreeMap::new();
    for (image, filter) in slices {
        groups.entry(filter).or_default().push(image);
    }
    groups
        .into_iter()
        .map(|(filter, images)| slice(&images, &filter))
        .collect()
}

fn order_from_slices(mut slices: Vec<Value>, exceptions: &[String]) -> Value {
    let mut order = if slices.len() == 1 {
        slices.pop().expect("invariant: exactly one slice")
    } else {
        json!({"selections": slices})
    };
    order["schemaVersion"] = json!(1);
    if !exceptions.is_empty() {
        order["slugs"] = json!(exceptions);
    }
    order
}

fn serialize(value: &(impl Serialize + ?Sized)) -> Result<String, CoreError> {
    serde_json::to_string(value)
        .map_err(|error| invalid(format!("cannot serialize generated work order: {error}")))
}

fn invalid(detail: impl Into<String>) -> CoreError {
    CoreError::WorkOrder {
        field: "jobs".to_owned(),
        detail: detail.into(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    use crate::testing::WorkOrderWorkspace;

    const PATH_BASE: &str = "base: {path: ./not-read.img}";

    fn selected(input: &str, members: &[Arc<Target>]) -> BuildSchedule {
        let order = WorkOrder::parse(&format!("schemaVersion: 1\n{input}")).unwrap();
        schedule::schedule(
            &schedule::select_work_order(&order, members).unwrap(),
            members,
        )
        .unwrap()
    }

    fn round_trip(jobs: &[WorkOrderJob], original: &BuildSchedule, members: &[Arc<Target>]) {
        let mut requested = BTreeSet::new();
        let mut scheduled = BTreeSet::new();
        for job in jobs {
            let json = serialize(job.work_order()).unwrap();
            let order = WorkOrder::parse(&json).unwrap();
            let roots = schedule::select_work_order(&order, members).unwrap();
            let plan = schedule::schedule(&roots, members).unwrap();
            assert_eq!(plan.cells().len(), job.cell_count());
            assert_eq!(
                plan.targets()
                    .iter()
                    .map(|t| t.name().to_owned())
                    .collect::<BTreeSet<_>>(),
                job.images().iter().cloned().collect()
            );
            for slug in plan.requested() {
                assert!(
                    requested.insert(slug.clone()),
                    "duplicate requested root {slug}"
                );
            }
            for cell in plan.cells() {
                assert!(
                    scheduled.insert(cell.slug.to_string()),
                    "duplicate scheduled cell {}",
                    cell.slug
                );
            }
        }
        assert_eq!(&requested, original.requested());
        assert_eq!(scheduled, cell_slugs(original.cells()));
    }

    fn weighted(workspace: &WorkOrderWorkspace, name: &str, count: usize) -> Arc<Target> {
        let formats = [
            "cosi",
            "vhd",
            "vhd-fixed",
            "vhdx",
            "qcow2",
            "raw",
            "iso",
            "pxe-dir",
        ];
        let outputs = formats[..count]
            .iter()
            .map(|format| format!("{{format: {format}}}"))
            .collect::<Vec<_>>()
            .join(", ");
        workspace.target(name, &format!("{PATH_BASE}\noutputs: [{outputs}]"))
    }

    #[test]
    fn paired_cells_and_shared_producers_do_not_join_unrelated_coordinates() {
        let workspace = WorkOrderWorkspace::new();
        let base = workspace.target(
            "base",
            &format!("{PATH_BASE}\nmatrix: {{arch: [amd64, arm64]}}"),
        );
        let left = workspace.target(
            "left",
            "base: {image: base}\nmatrix: {arch: [amd64, arm64]}",
        );
        let right = workspace.target("right", &format!(
            "{PATH_BASE}\nmatrix: {{arch: [amd64, arm64]}}\ninputs: [{{name: data, image: base}}]"
        ));
        let independent = workspace.target("independent", PATH_BASE);
        let members = [base, left, right, independent];
        let plan = selected(
            "cells: [left_amd64_cosi, right_amd64_cosi, left_arm64_cosi, independent_amd64_cosi]",
            &members,
        );
        let jobs = work_order_jobs(&plan, &members, None).unwrap();
        assert_eq!(jobs.len(), 3);
        let shared = jobs
            .iter()
            .find(|job| job.images().contains(&"right".to_owned()))
            .unwrap();
        assert_eq!(shared.images(), ["base", "left", "right"]);
        assert_eq!(shared.cell_count(), 3);
        round_trip(&jobs, &plan, &members);
        let packed = work_order_jobs(&plan, &members, NonZeroUsize::new(1)).unwrap();
        assert_eq!(packed.len(), 1);
        round_trip(&packed, &plan, &members);
    }

    #[test]
    fn independent_coordinates_keep_their_formats_and_dependency_chains_together() {
        let workspace = WorkOrderWorkspace::new();
        let system = workspace.target(
            "system",
            &format!(
                "{PATH_BASE}\nmatrix: {{variant: [standard, eval], machine: [qemu, hyperv]}}\n\
                 outputs: [{{format: cosi}}, {{format: vhd-fixed}}]"
            ),
        );
        let installer = workspace.target(
            "installer",
            &format!(
                "{PATH_BASE}\nmatrix: {{machine: [qemu, hyperv]}}\n\
                 outputs: [{{format: iso}}, {{format: pxe-tar}}]\n\
                 inputs: [{{name: payload, image: system, output: cosi, cell: {{variant: standard}}}}]"
            ),
        );
        let members = [system, installer];
        let plan = selected("images: [system, installer]", &members);
        assert_eq!(plan.cells().len(), 12);
        for cap in [None, NonZeroUsize::new(4), NonZeroUsize::new(99)] {
            let jobs = work_order_jobs(&plan, &members, cap).unwrap();
            let mut counts: Vec<_> = jobs.iter().map(WorkOrderJob::cell_count).collect();
            counts.sort_unstable();
            assert_eq!(counts, [2, 2, 4, 4]);
            round_trip(&jobs, &plan, &members);
            for job in &jobs {
                let roots = schedule::select_work_order(job.work_order(), &members).unwrap();
                let actual = schedule::schedule(&roots, &members).unwrap();
                let machines: BTreeSet<_> = actual
                    .cells()
                    .iter()
                    .map(|cell| cell.axes["machine"].as_str())
                    .collect();
                assert_eq!(machines.len(), 1);
                let variants: BTreeSet<_> = actual
                    .cells()
                    .iter()
                    .filter(|cell| cell.target.name() == "system")
                    .map(|cell| cell.axes["variant"].as_str())
                    .collect();
                assert_eq!(variants.len(), 1);
            }
        }
        let packed = work_order_jobs(&plan, &members, NonZeroUsize::new(2)).unwrap();
        assert_eq!(packed.len(), 2);
        assert!(packed.iter().all(|job| job.cell_count() == 6));
        round_trip(&packed, &plan, &members);
        let mut reversed = members.clone();
        reversed.reverse();
        let reversed_plan = selected("images: [installer, system]", &reversed);
        let repeated = work_order_jobs(&reversed_plan, &reversed, NonZeroUsize::new(2)).unwrap();
        assert_eq!(
            packed
                .iter()
                .map(|job| (job.key(), serialize(job.work_order()).unwrap()))
                .collect::<Vec<_>>(),
            repeated
                .iter()
                .map(|job| (job.key(), serialize(job.work_order()).unwrap()))
                .collect::<Vec<_>>()
        );
    }

    #[test]
    fn depends_on_joins_all_scheduled_coordinates_of_both_images() {
        let workspace = WorkOrderWorkspace::new();
        let members = [
            workspace.target(
                "prepare",
                &format!("{PATH_BASE}\nmatrix: {{part: [one, two]}}"),
            ),
            workspace.target(
                "consumer",
                &format!("{PATH_BASE}\nmatrix: {{variant: [small, large]}}\ndependsOn: [prepare]"),
            ),
            workspace.target("independent", PATH_BASE),
        ];
        let plan = selected("images: [consumer, independent]", &members);
        let jobs = work_order_jobs(&plan, &members, None).unwrap();
        assert_eq!(jobs.len(), 2);
        let barrier = jobs
            .iter()
            .find(|job| job.images().contains(&"prepare".to_owned()))
            .unwrap();
        assert_eq!(barrier.images(), ["consumer", "prepare"]);
        assert_eq!(barrier.cell_count(), 4);
        round_trip(&jobs, &plan, &members);
    }

    #[test]
    fn lpt_caps_no_padding_and_stable_ties() {
        let workspace = WorkOrderWorkspace::new();
        let members: Vec<Arc<Target>> = [("a", 8), ("b", 7), ("c", 6), ("d", 5), ("e", 4)]
            .into_iter()
            .map(|(name, count)| weighted(&workspace, name, count))
            .collect();
        let plan = selected("images: [a, b, c, d, e]", &members);
        for cap in [None, NonZeroUsize::new(5), NonZeroUsize::new(9)] {
            let jobs = work_order_jobs(&plan, &members, cap).unwrap();
            assert_eq!(jobs.len(), 5);
            round_trip(&jobs, &plan, &members);
        }
        let jobs = work_order_jobs(&plan, &members, NonZeroUsize::new(3)).unwrap();
        let mut layout: Vec<_> = jobs
            .iter()
            .map(|job| (job.images().to_vec(), job.cell_count()))
            .collect();
        layout.sort();
        assert_eq!(
            layout,
            [
                (vec!["a".to_owned()], 8),
                (vec!["b".to_owned(), "e".to_owned()], 11),
                (vec!["c".to_owned(), "d".to_owned()], 11)
            ]
        );
        round_trip(&jobs, &plan, &members);
        let mut reverse = members.clone();
        reverse.reverse();
        let reversed = selected("images: [e, d, c, b, a]", &reverse);
        let reversed = work_order_jobs(&reversed, &reverse, NonZeroUsize::new(3)).unwrap();
        assert_eq!(
            jobs.iter()
                .map(|job| (job.key(), serialize(job.work_order()).unwrap()))
                .collect::<Vec<_>>(),
            reversed
                .iter()
                .map(|job| (job.key(), serialize(job.work_order()).unwrap()))
                .collect::<Vec<_>>()
        );
        let ties: Vec<Arc<Target>> = ["f", "g", "h", "i"]
            .into_iter()
            .map(|name| weighted(&workspace, name, 2))
            .collect();
        let equal_plan = selected("images: [i, h, g, f]", &ties);
        let tied_jobs = work_order_jobs(&equal_plan, &ties, NonZeroUsize::new(2)).unwrap();
        let mut layout: Vec<_> = tied_jobs.iter().map(|job| job.images().to_vec()).collect();
        layout.sort();
        assert_eq!(layout, [vec!["f", "h"], vec!["g", "i"]]);
        round_trip(&tied_jobs, &equal_plan, &ties);
    }

    #[test]
    fn shortest_tested_encodings_are_verified_with_no_extra_roots_or_cells() {
        let workspace = WorkOrderWorkspace::new();
        let name = "long_image_name_for_compact_filtered_orders";
        let image = workspace.target(name, &format!(
            "{PATH_BASE}\nmatrix: {{variant: [one, two, three, four], arch: [amd64, arm64]}}\noutputs: [{{format: cosi}}, {{format: vhd}}]"
        ));
        let members = [image];
        let cap = NonZeroUsize::new(1);
        let plan = selected(&format!("images: [{name}]"), &members);
        let jobs = work_order_jobs(&plan, &members, cap).unwrap();
        let encoded = serialize(jobs[0].work_order()).unwrap();
        assert!(encoded.contains("\"images\""));
        assert!(!encoded.contains("\"select\""));
        round_trip(&jobs, &plan, &members);
        let filtered = selected(
            &format!("images: [{name}]\nselect: {{arch: [amd64]}}"),
            &members,
        );
        let jobs = work_order_jobs(&filtered, &members, cap).unwrap();
        assert!(
            serialize(jobs[0].work_order())
                .unwrap()
                .contains("\"select\"")
        );
        round_trip(&jobs, &filtered, &members);
        let exact = selected(&format!("cells: [{name}_one_amd64_vhd]"), &members);
        let jobs = work_order_jobs(&exact, &members, None).unwrap();
        assert!(
            serialize(jobs[0].work_order())
                .unwrap()
                .contains("\"cells\"")
        );
        round_trip(&jobs, &exact, &members);
        let additive = selected(
            &format!("images: [{name}]\nselect: {{arch: [amd64]}}\nslugs: [{name}_one_arm64_cosi]"),
            &members,
        );
        let jobs = work_order_jobs(&additive, &members, cap).unwrap();
        assert!(
            serialize(jobs[0].work_order())
                .unwrap()
                .contains("\"slugs\"")
        );
        round_trip(&jobs, &additive, &members);
    }

    #[test]
    fn invalid_optional_filters_preserve_whole_image_and_exact_orders() {
        let workspace = WorkOrderWorkspace::new();
        let members = [
            workspace.target("foundation", PATH_BASE),
            workspace.target(
                "gizmo",
                "base: {image: foundation}\nmatrix: {variant: [' ', ordinary]}",
            ),
        ];
        for input in ["images: [gizmo]", "cells: ['gizmo_ _amd64_cosi']"] {
            let plan = selected(input, &members);
            let jobs = work_order_jobs(&plan, &members, None).unwrap();
            assert_eq!(jobs.len(), 1);
            assert_eq!(jobs[0].images(), ["foundation", "gizmo"]);
            round_trip(&jobs, &plan, &members);
        }
    }

    #[test]
    fn names_are_ascii_bounded_unambiguous_and_collisions_are_errors() {
        let scheduled = BTreeSet::from(["cell".to_owned()]);
        let first = job_key(&["a-b".to_owned()], &scheduled).unwrap();
        let second = job_key(&["a.b".to_owned()], &scheduled).unwrap();
        assert_ne!(first, second);
        assert_ne!(
            job_key(&["a_b".to_owned(), "c".to_owned()], &scheduled).unwrap(),
            job_key(&["a".to_owned(), "b_c".to_owned()], &scheduled).unwrap()
        );
        assert_ne!(
            first,
            job_key(&["a-b".to_owned()], &BTreeSet::from(["other".to_owned()])).unwrap()
        );
        let long = job_key(&[format!("9_{}", "名".repeat(130))], &scheduled).unwrap();
        assert!(long.len() <= MAX_LEG_KEY_LEN);
        assert!(long.starts_with(|c: char| c.is_ascii_alphabetic()));
        assert!(long.chars().all(|c| c.is_ascii_alphanumeric() || c == '_'));
        let mut used = BTreeSet::new();
        check_key(&first, &mut used).unwrap();
        let error = check_key(&first, &mut used).unwrap_err();
        assert!(
            matches!(error, CoreError::WorkOrderJobCollision { .. }),
            "got {error:?}"
        );
    }
}
