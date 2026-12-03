/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 */

import "cockpit-dark-theme";
import React from 'react';

import { createRoot } from 'react-dom/client';

import 'patternfly/patternfly-6-cockpit.scss';
import { Application } from './app.tsx';
import './quadlets.scss';

document.addEventListener("DOMContentLoaded", () => {
    createRoot(document.getElementById('app')!).render(<Application />);
});
