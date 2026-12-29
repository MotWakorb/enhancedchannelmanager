/**
 * StickySectionNav notices a section that is RENAMED in place
 * (bead enhancedchannelmanager-0y596).
 *
 * The rail's observer used to watch only childList. A rename changes neither
 * a child list nor, when React updates a lone text child, anything but the
 * text node's nodeValue (characterData); a `data-section-label` change is an
 * attribute mutation. Both left the rail on the OLD label indefinitely. The
 * real case: renaming a cross-instance sync target rewrites the task name
 * that the section label is read from.
 *
 * The negative tests guard what widening the observer could break: discover()
 * writes `id` and a class onto sections, and the rail itself lives inside the
 * observed container, so a careless observer re-fires on its own writes.
 */
import { useRef, useState } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { StickySectionNav } from './StickySectionNav';

class IntersectionObserverMock {
  observe() {}
  disconnect() {}
  unobserve() {}
}

function Harness({ mode }: { mode: 'heading' | 'attribute' | 'id' }) {
  const ref = useRef<HTMLDivElement>(null);
  const [name, setName] = useState('Alpha');
  const [counter, setCounter] = useState(0);
  return (
    <div ref={ref}>
      <StickySectionNav containerRef={ref} selector=".target" routeKey="settings-test" />
      <button type="button" onClick={() => setName('Renamed')}>rename</button>
      <button type="button" onClick={() => setCounter((c) => c + 1)}>tick</button>
      <span data-testid="counter">{counter}</span>
      {mode === 'heading' && (
        <section className="target"><h3>{name}</h3></section>
      )}
      {mode === 'attribute' && (
        <section className="target" data-section-label={name}><h3>Fixed heading</h3></section>
      )}
      {mode === 'id' && (
        <section className="target" data-section-id={name === 'Alpha' ? 'old-id' : 'new-id'}><h3>Alpha</h3></section>
      )}
      <section className="target"><h3>Beta</h3></section>
    </div>
  );
}

describe('StickySectionNav rename (bead 0y596)', () => {
  beforeEach(() => {
    vi.stubGlobal('IntersectionObserver', IntersectionObserverMock);
    vi.stubGlobal('matchMedia', vi.fn().mockReturnValue({ matches: false }));
    window.history.replaceState(null, '', '#settings/test');
  });

  it('updates the rail when a heading text node is renamed in place', async () => {
    render(<Harness mode="heading" />);
    expect(await screen.findByRole('button', { name: 'Alpha' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'rename' }));
    expect(await screen.findByRole('button', { name: 'Renamed' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Alpha' })).not.toBeInTheDocument();
  });

  it('updates the rail when data-section-label changes', async () => {
    render(<Harness mode="attribute" />);
    expect(await screen.findByRole('button', { name: 'Alpha' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'rename' }));
    expect(await screen.findByRole('button', { name: 'Renamed' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Alpha' })).not.toBeInTheDocument();
  });

  it('follows a changed data-section-id so the rail and the anchor agree', async () => {
    render(<Harness mode="id" />);
    await screen.findByRole('button', { name: 'Alpha' });
    expect(document.getElementById('old-id')).not.toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'rename' }));
    await waitFor(() => expect(document.getElementById('new-id')).not.toBeNull());
    fireEvent.click(screen.getByRole('button', { name: 'Alpha' }));
    expect(window.location.hash).toBe('#settings/test?section=new-id');
  });

  it('settles after a rename: no observer feedback loop from its own writes', async () => {
    const { container } = render(<Harness mode="heading" />);
    await screen.findByRole('button', { name: 'Alpha' });
    const records: number[] = [];
    const watcher = new MutationObserver((list) => records.push(list.length));
    watcher.observe(container, { childList: true, subtree: true, attributes: true, characterData: true });

    fireEvent.click(screen.getByRole('button', { name: 'rename' }));
    await screen.findByRole('button', { name: 'Renamed' });
    // Let any feedback loop run: a loop keeps producing records.
    await act(async () => { await new Promise((r) => setTimeout(r, 120)); });
    watcher.takeRecords();
    const settled = records.length;
    await act(async () => { await new Promise((r) => setTimeout(r, 120)); });
    expect(records.length).toBe(settled);
    expect(settled).toBeLessThan(8);
  });

  it('does not re-run section tracking for an unrelated text change', async () => {
    const add = vi.spyOn(HTMLElement.prototype, 'addEventListener');
    render(<Harness mode="heading" />);
    await screen.findByRole('button', { name: 'Alpha' });
    await act(async () => { await new Promise((r) => setTimeout(r, 30)); });
    const scrollBinds = () => add.mock.calls.filter(([type]) => type === 'scroll').length;
    const before = scrollBinds();
    fireEvent.click(screen.getByRole('button', { name: 'tick' }));
    fireEvent.click(screen.getByRole('button', { name: 'tick' }));
    await act(async () => { await new Promise((r) => setTimeout(r, 60)); });
    expect(screen.getByTestId('counter')).toHaveTextContent('2');
    expect(scrollBinds()).toBe(before);
    add.mockRestore();
  });
});
