'use client';

import { useEffect, useState } from 'react';

// Help Center manual for this tool, served by the AI Dashboard on the same origin
// (ai.txamfoundation.com/help). Same floating bubble as the other fleet tools; opens
// in a new tab so nothing in the dashboard is lost.
const TOOL_ID = 'inference-cluster';

export default function HelpButton() {
  const [from, setFrom] = useState('');
  useEffect(() => {
    const update = () => setFrom(window.location.pathname + window.location.search);
    update();
    window.addEventListener('popstate', update);
    return () => window.removeEventListener('popstate', update);
  }, []);
  if (!from) return null;
  return (
    <a
      href={`/help/${TOOL_ID}?from=${encodeURIComponent(from)}`}
      target="_blank"
      rel="noopener"
      onMouseEnter={() => setFrom(window.location.pathname + window.location.search)}
      title="Open the manual for this page"
      aria-label="Open help manual"
      style={{ position: 'fixed', bottom: 20, right: 80, zIndex: 40, width: 48, height: 48, borderRadius: 9999, background: '#500000', color: '#fff', display: 'flex', alignItems: 'center', justifyContent: 'center', boxShadow: '0 10px 15px rgba(0,0,0,0.3)' }}
    >
      <svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <circle cx="12" cy="12" r="10" />
        <path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3" />
        <path d="M12 17h.01" />
      </svg>
    </a>
  );
}
