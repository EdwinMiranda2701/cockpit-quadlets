/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 *
 * Applying image updates: runs update.py with the request updateplan.ts builds from the reviewed plan.
 */

import { readFile } from './backend';
import { editProgram, runHelper } from './edit';
import type { Change, Line } from './edit';
import update from './update.py';
import { pinChange as pinChangeWith, updateRequest } from './updateplan';
import type { PlannedImage, UpdateOptions, UpdatePlan } from './updateplan';

export { healthMode, mergeEntries, planImage, planUpdate } from './updateplan';
export type { HealthMode, PlannedImage, UpdatePlan } from './updateplan';

export const pinChange = (images: PlannedImage[]): Promise<Change | null> => pinChangeWith(images, readFile);

export type ImageState = "pending" | "pulling" | "pulled" | "restarting" | "checking" | "updated" | "service-failing" | "up-to-date" | "not-restarted" | "failed";

export interface ImageResult {
    ref: string;
    pull: string; // what was pulled (a pin: its new tag)
    pin: boolean;
    state: ImageState;
    detail: string | null;
    oldId: string | null; // the image it ran before, kept by podman until it is pruned; null: unknown
    newId: string | null;
    command: string | null; // how to go back to oldId by hand
}

export interface PullResult { image: string; ok: boolean; error: string | null; oldId: string | null; newId: string | null }

// healthy: its health check passes; running: no health check, stayed up; restarting: a crash loop
export type ServiceState = "healthy" | "running" | "restarting" | "failed" | "not-restarted";
export interface ServiceResult { service: string; state: ServiceState; detail: string | null }

export interface UpdateResult {
    images: ImageResult[];
    pulls: PullResult[];
    services: ServiceResult[];
    restartError: string | null;
    notes: string[];
    error?: { message: string; detail: string | null };
}

export function applyUpdate(plan: UpdatePlan, opts: UpdateOptions, onLine: (l: Line) => void): Promise<UpdateResult> {
    let req;
    try {
        req = updateRequest(plan, opts);
    } catch (e) {
        return Promise.reject(e);
    }
    return runHelper<UpdateResult>(["AS_LIBRARY = True", ...editProgram, update], req, onLine);
}
