/*
 * SPDX-License-Identifier: LGPL-2.1-or-later
 */

import React, { useLayoutEffect, useRef } from 'react';

/* Keep the page from clamping its scroll position when loaded content becomes a spinner. */
export const KeepHeight = ({ children }: { children: React.ReactNode }) => {
    const ref = useRef<HTMLDivElement>(null);
    useLayoutEffect(() => {
        const element = ref.current!;
        const rememberHeight = () => {
            if (!element.querySelector('.quadlet-loading'))
                element.style.setProperty('--quadlet-settled-height', `${element.getBoundingClientRect().height}px`);
        };
        const observer = new ResizeObserver(rememberHeight);
        observer.observe(element);
        rememberHeight();
        return () => observer.disconnect();
    }, []);
    return <div ref={ref} className="quadlet-keep-height">{children}</div>;
};
