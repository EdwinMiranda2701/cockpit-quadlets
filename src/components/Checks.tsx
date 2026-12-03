/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Checks: advice about the unit files (plaintext passwords, missing :Z, ...), never outages. The Checks
 * tab lists them for every unit, grouped by check so one fix covers every unit that has it; stack and
 * service pages show their own with the same list.
 */

import React, { useState } from 'react';

import { Button } from "@patternfly/react-core/dist/esm/components/Button";
import { ExpandableSection } from "@patternfly/react-core/dist/esm/components/ExpandableSection";
import { ExclamationCircleIcon } from '@patternfly/react-icons/dist/esm/icons/exclamation-circle-icon';
import { ExclamationTriangleIcon } from '@patternfly/react-icons/dist/esm/icons/exclamation-triangle-icon';
import { InfoCircleIcon } from '@patternfly/react-icons/dist/esm/icons/info-circle-icon';

import type { CheckGroup } from '../lib/checks';
import { plural } from '../lib/format';

import { useActions } from './Actions';
import { UnitLink } from './common';

export const SEVERITY_ICON = {
    danger: <ExclamationCircleIcon className="quadlet-att-icon danger" />,
    warning: <ExclamationTriangleIcon className="quadlet-att-icon warning" />,
    info: <InfoCircleIcon className="quadlet-att-icon info" />,
};

const withCode = (text: string) => text.split(/`([^`]+)`/).map((part, i) => i % 2 ? <code key={i}>{part}</code> : part);

const Row = ({ group, from, single }: { group: CheckGroup, from: string | undefined, single: boolean }) => {
    const actions = useActions();
    return (
        <li>
            {SEVERITY_ICON[group.severity]}
            <div className="quadlet-att-text">
                <div className="quadlet-att-title">{group.title}</div>
                {group.summary && <div className="quadlet-att-detail">{withCode(group.summary)}</div>}
                {!single &&
                    <div className="quadlet-att-detail">
                        {group.units.map((u, i) => <React.Fragment key={u.rel}>{i > 0 && ", "}<UnitLink unit={u} from={from} /></React.Fragment>)}
                    </div>}
            </div>
            {group.fixLabel &&
                <Button variant="secondary" size="sm" onClick={() => actions.fix(group.id, group.pairs)}>{group.fixLabel}</Button>}
        </li>
    );
};

/* Problems first; suggestions (info) stay folded. from: the stack whose page this is (unit links drop its
 * name); single: the page of one unit, which needn't name it. */
export const CheckList = ({ groups, from, single = false, children }: {
    groups: CheckGroup[], from?: string, single?: boolean, children?: React.ReactNode,
}) => {
    const [showInfo, setShowInfo] = useState(false);
    const major = groups.filter(g => g.severity !== "info");
    const info = groups.filter(g => g.severity === "info");
    return (
        <>
            {(major.length > 0 || children) &&
                <ul className="quadlet-attention quadlet-checks">
                    {major.map(g => <Row key={g.key} group={g} from={from} single={single} />)}
                    {children}
                </ul>}
            {info.length > 0 &&
                <ExpandableSection isExpanded={showInfo} onToggle={(_ev, v) => setShowInfo(v)} isIndented={false}
                                   toggleText={`${plural(info.length, "suggestion", "suggestions")}: ${info.map(g => g.title.toLowerCase()).join(", ")}`}>
                    <ul className="quadlet-attention quadlet-checks">
                        {info.map(g => <Row key={g.key} group={g} from={from} single={single} />)}
                    </ul>
                </ExpandableSection>}
        </>
    );
};
