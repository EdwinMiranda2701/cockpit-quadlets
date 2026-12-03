/* SPDX-License-Identifier: LGPL-2.1-or-later */

// English only (no gettext): "1 quadlet", "3 quadlets"
export const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;
