// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/main.js @ 6c8ed97.
// Adapted: the pages later tracker jobs fill (Overview, Factories, Sources, Settings, Products)
// render Magrathea's page header and empty state until then.

import { href } from "../lib/router.js";
import { EmptyState } from "../ui/empty-state.js";
import { Page } from "../ui/layout.js";
import { Link } from "../ui/link.js";
import { PageHeader } from "../ui/page-header.js";

/**
 * A page that exists in the rail but has no content yet.
 * @param {{title: string}} props
 * @returns {object} vnode
 */
export function PlaceholderView({ title }) {
  return Page({ template: "T1" }, PageHeader({ title }),
    EmptyState({ message: `${title} is not available yet.`, action: Link({ label: "Go to Agents", href: href("agents") }) }));
}
