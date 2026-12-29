/**
 * Tests for ConditionEditor component.
 *
 * The editor uses a three-part layout: Field dropdown (CustomSelect),
 * Operator dropdown (CustomSelect), Value input.
 */
import { describe, it, expect, beforeAll, afterAll, afterEach, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import {
  server,
  resetMockDataStore,
} from '../../test/mocks/server';
import { ConditionEditor } from './ConditionEditor';

// Setup MSW server
beforeAll(() => server.listen({ onUnhandledRequest: 'error' }));
afterEach(() => {
  server.resetHandlers();
  resetMockDataStore();
});
afterAll(() => server.close());

describe('ConditionEditor', () => {
  describe('rendering', () => {
    it('renders field and operator dropdowns', () => {
      const { container } = render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      // Should have two CustomSelect elements (field + operator)
      const selects = container.querySelectorAll('.custom-select');
      expect(selects.length).toBeGreaterThanOrEqual(2);
    });

    it('renders remove button', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      expect(screen.getByRole('button', { name: /remove/i })).toBeInTheDocument();
    });

    it('displays field and operator labels separately', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      // Field shows "Stream Name", Operator shows "Contains"
      expect(screen.getByText(/stream name/i)).toBeInTheDocument();
      expect(screen.getByText(/^Contains$/)).toBeInTheDocument();
    });
  });

  describe('condition types', () => {
    it('renders text input for string value conditions', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains', value: 'ESPN' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      const input = screen.getByRole('textbox');
      expect(input).toHaveValue('ESPN');
    });

    it('renders dropdown for quality conditions', () => {
      const { container } = render(
        <ConditionEditor
          condition={{ type: 'quality_min', value: 720 }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      // Quality now uses a CustomSelect dropdown with preset options
      const selects = container.querySelectorAll('.custom-select');
      expect(selects.length).toBe(3); // field + operator + value
      // Should display the selected quality label
      expect(screen.getByText(/HD.*720p/)).toBeInTheDocument();
    });

    it('renders regex input with validation for pattern conditions', () => {
      const { container } = render(
        <ConditionEditor
          condition={{ type: 'stream_name_matches', value: '.*ESPN.*' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      const input = screen.getByRole('textbox');
      expect(input).toHaveValue('.*ESPN.*');
      // Check for the regex hint
      expect(container.querySelector('.condition-hint')).toHaveTextContent('Regex');
    });

    it('shows "Does Not Match (Regex)" for a negated regex condition', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_name_matches', value: '.*FOX.*', negate: true }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      const input = screen.getByRole('textbox');
      expect(input).toHaveValue('.*FOX.*');
      expect(screen.getByText(/Does Not Match.*Regex/i)).toBeInTheDocument();
    });

    it('renders no value input for existence conditions', () => {
      render(
        <ConditionEditor
          condition={{ type: 'has_channel', value: true }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      // has_channel maps to field "Channel" with operator "Exists" - no value input
      expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
      expect(screen.queryByRole('spinbutton')).not.toBeInTheDocument();
    });

    it('renders no value input for valueless conditions', () => {
      render(
        <ConditionEditor
          condition={{ type: 'always' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
      expect(screen.queryByRole('spinbutton')).not.toBeInTheDocument();
    });
  });

  describe('channel_in_group (GH856)', () => {
    beforeAll(() => {
      // jsdom omits scrolling; CustomSelect scrolls the highlighted search result.
      Element.prototype.scrollIntoView = vi.fn();
    });

    it('selects a channel group by name, emits an integer ID, and reloads its label', async () => {
      const user = userEvent.setup();
      const onChange = vi.fn();
      server.use(http.get('/api/channel-groups', () => HttpResponse.json([
        { id: 42, name: 'Sports', channel_count: 2 },
        { id: 43, name: 'News', channel_count: 1 },
      ])));
      const props = { onChange, onRemove: vi.fn() };
      const { container, rerender } = render(
        <ConditionEditor {...props} condition={{ type: 'always', connector: 'or' }} />
      );

      await user.click(screen.getByText('Always'));
      await user.click(screen.getByText('Channel Group'));
      expect(onChange).toHaveBeenLastCalledWith({ type: 'channel_in_group', value: '', connector: 'or' });
      rerender(<ConditionEditor {...props} condition={onChange.mock.lastCall![0]} showValidation />);
      expect(screen.getByRole('alert')).toHaveTextContent('Value is required');

      const trigger = container.querySelector('.condition-value-select button');
      expect(trigger).toBeTruthy();
      await user.click(trigger!);
      await user.type(screen.getByPlaceholderText('Search...'), 'Sports');
      await user.click(await screen.findByText('Sports (2)'));
      expect(onChange).toHaveBeenLastCalledWith({ type: 'channel_in_group', value: 42, connector: 'or' });

      const persisted = JSON.parse(JSON.stringify(onChange.mock.lastCall![0]));
      rerender(<ConditionEditor {...props} condition={persisted} showValidation />);
      expect(screen.getByText('Sports (2)')).toBeInTheDocument();
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();
      await user.click(container.querySelector('.condition-value-select button')!);
      await user.click(await screen.findByText('News (1)'));
      expect(onChange).toHaveBeenLastCalledWith({ type: 'channel_in_group', value: 43, connector: 'or' });
    });
  });

  describe('provider_is (M3U account dropdown)', () => {
    // Policy decision of 2026-08-19 (bead 6qvts): Dispatcharr's internal "custom"
    // account is filtered from every list/select surface, including this one.
    it('omits the internal "custom" account from the provider options', async () => {
      const user = userEvent.setup();
      server.use(
        http.get('/api/providers', () =>
          HttpResponse.json([
            { id: 1, name: 'custom' },
            { id: 2, name: 'Real Provider' },
          ])
        )
      );

      const { container } = render(
        <ConditionEditor
          condition={{ type: 'provider_is', value: '' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      await user.click(container.querySelector('.condition-value-select button')!);
      expect(await screen.findByText('Real Provider')).toBeInTheDocument();
      expect(screen.queryByText('custom')).not.toBeInTheDocument();
      expect(screen.queryByText('custom (internal)')).not.toBeInTheDocument();
    });

    // Review S5: a saved rule that already targets the hidden account must
    // show it, labelled, rather than a blank "Select...".
    it('keeps a saved "custom" provider visible, labelled as internal', async () => {
      const user = userEvent.setup();
      server.use(
        http.get('/api/providers', () =>
          HttpResponse.json([
            { id: 1, name: 'custom' },
            { id: 2, name: 'Real Provider' },
          ])
        )
      );

      const { container } = render(
        <ConditionEditor
          condition={{ type: 'provider_is', value: 1 }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      const trigger = container.querySelector('.condition-value-select button') as HTMLElement;
      await waitFor(() => expect(trigger).toHaveTextContent('custom (internal)'));
      await user.click(trigger);
      const listbox = await screen.findByRole('listbox');
      const options = Array.from(listbox.querySelectorAll('[role="option"]')).map((o) => o.textContent?.trim());
      expect(options).toEqual(['custom (internal)', 'Real Provider']);
    });
  });

  describe('stream_group_is (provider group dropdown)', () => {
    it('parses a stream_group_is condition to the Stream Group Is field with Is operator', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_group_is', value: 'USA Sports' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      expect(screen.getByText(/stream group is/i)).toBeInTheDocument();
      expect(screen.getByText(/^Is$/)).toBeInTheDocument();
    });

    it('parses a negated stream_group_is condition to the Is Not operator', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_group_is', value: 'USA Sports', negate: true }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      expect(screen.getByText(/^Is Not$/)).toBeInTheDocument();
    });

    it('populates the value dropdown from getStreamGroups() with real provider groups', async () => {
      const user = userEvent.setup();
      server.use(
        http.get('/api/stream-groups', () =>
          HttpResponse.json([
            { name: 'USA Sports', count: 12 },
            { name: 'UK Entertainment', count: 5 },
          ])
        )
      );

      const { container } = render(
        <ConditionEditor
          condition={{ type: 'stream_group_is', value: '' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      const valueSelect = container.querySelectorAll('.custom-select')[2];
      const trigger = valueSelect?.querySelector('button');
      expect(trigger).toBeTruthy();
      await user.click(trigger!);

      await waitFor(() => {
        expect(screen.getByText(/USA Sports \(12\)/)).toBeInTheDocument();
        expect(screen.getByText(/UK Entertainment \(5\)/)).toBeInTheDocument();
      });
    });

    it('builds a stream_group_is condition with the selected group NAME as the value (not an id)', async () => {
      const user = userEvent.setup();
      const onChange = vi.fn();
      server.use(
        http.get('/api/stream-groups', () =>
          HttpResponse.json([{ name: 'USA Sports', count: 12 }])
        )
      );

      const { container } = render(
        <ConditionEditor
          condition={{ type: 'stream_group_is', value: '' }}
          onChange={onChange}
          onRemove={vi.fn()}
        />
      );

      const valueSelect = container.querySelectorAll('.custom-select')[2];
      const trigger = valueSelect?.querySelector('button');
      await user.click(trigger!);
      await waitFor(() => screen.getByText(/USA Sports \(12\)/));
      await user.click(screen.getByText(/USA Sports \(12\)/));

      expect(onChange).toHaveBeenCalledWith(
        expect.objectContaining({ type: 'stream_group_is', value: 'USA Sports' })
      );
    });

    it('sets negate:true when Is Not is selected for stream_group_is', async () => {
      const user = userEvent.setup();
      const onChange = vi.fn();

      render(
        <ConditionEditor
          condition={{ type: 'stream_group_is', value: 'USA Sports' }}
          onChange={onChange}
          onRemove={vi.fn()}
        />
      );

      const operatorTrigger = screen.getByText(/^Is$/).closest('button')!;
      await user.click(operatorTrigger);
      await user.click(screen.getByText(/^Is Not$/));

      expect(onChange).toHaveBeenCalledWith(
        expect.objectContaining({ type: 'stream_group_is', negate: true, value: 'USA Sports' })
      );
    });
  });

  describe('onChange handling', () => {
    it('calls onChange when operator is changed', async () => {
      const user = userEvent.setup();
      const onChange = vi.fn();

      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains', value: 'test' }}
          onChange={onChange}
          onRemove={vi.fn()}
        />
      );

      // Click the operator dropdown trigger (contains text "Contains")
      const operatorTrigger = screen.getByText(/^Contains$/).closest('button')!;
      await user.click(operatorTrigger);
      // Select "Matches (Regex)" from the dropdown
      await user.click(screen.getByText(/Matches.*Regex/i));

      expect(onChange).toHaveBeenCalledWith(
        expect.objectContaining({ type: 'stream_name_matches' })
      );
    });

    it('sets negate:true when "Does Not Match (Regex)" is selected', async () => {
      const user = userEvent.setup();
      const onChange = vi.fn();

      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains', value: 'test' }}
          onChange={onChange}
          onRemove={vi.fn()}
        />
      );

      const operatorTrigger = screen.getByText(/^Contains$/).closest('button')!;
      await user.click(operatorTrigger);
      await user.click(screen.getByText(/Does Not Match.*Regex/i));

      expect(onChange).toHaveBeenCalledWith(
        expect.objectContaining({ type: 'stream_name_matches', negate: true })
      );
    });

    it('calls onChange when value is updated', async () => {
      const user = userEvent.setup();
      const onChange = vi.fn();

      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains', value: '' }}
          onChange={onChange}
          onRemove={vi.fn()}
        />
      );

      const input = screen.getByRole('textbox');
      await user.type(input, 'N');

      await waitFor(() => {
        expect(onChange).toHaveBeenCalledWith(
          expect.objectContaining({ value: 'N' })
        );
      });
    });

    it('calls onChange when case_sensitive is toggled', async () => {
      const user = userEvent.setup();
      const onChange = vi.fn();

      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains', value: 'ESPN', case_sensitive: false }}
          onChange={onChange}
          onRemove={vi.fn()}
          showCaseSensitiveOption={true}
        />
      );

      const checkbox = screen.getByLabelText(/case sensitive/i);
      await user.click(checkbox);

      expect(onChange).toHaveBeenCalledWith(
        expect.objectContaining({ case_sensitive: true })
      );
    });
  });

  describe('onRemove handling', () => {
    it('calls onRemove when remove button is clicked', async () => {
      const user = userEvent.setup();
      const onRemove = vi.fn();

      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains' }}
          onChange={vi.fn()}
          onRemove={onRemove}
        />
      );

      await user.click(screen.getByRole('button', { name: /remove/i }));

      expect(onRemove).toHaveBeenCalled();
    });

    it('can be disabled from removing', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
          canRemove={false}
        />
      );

      expect(screen.queryByRole('button', { name: /remove/i })).not.toBeInTheDocument();
    });
  });

  describe('validation', () => {
    it('shows error for empty required value', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains', value: '' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
          showValidation={true}
        />
      );

      expect(screen.getByText(/value is required/i)).toBeInTheDocument();
    });

    it('shows error for invalid regex pattern', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_name_matches', value: '[invalid(' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
          showValidation={true}
        />
      );

      expect(screen.getByText(/invalid regex/i)).toBeInTheDocument();
    });

    it('shows quality dropdown with preset options', async () => {
      const user = userEvent.setup();
      const { container } = render(
        <ConditionEditor
          condition={{ type: 'quality_min', value: 1080 }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
          showValidation={true}
        />
      );

      // The value dropdown should show FHD / 1080p
      expect(screen.getByText(/FHD.*1080p/)).toBeInTheDocument();
      // Open the value dropdown to verify options
      const valueSelect = container.querySelectorAll('.custom-select')[2];
      const trigger = valueSelect?.querySelector('button');
      if (trigger) {
        await user.click(trigger);
        expect(screen.getByText(/UHD.*4K/)).toBeInTheDocument();
        expect(screen.getByText(/SD.*480p/)).toBeInTheDocument();
      }
    });
  });

  describe('condition options', () => {
    it('shows case sensitive option for string conditions', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains', value: 'test' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
          showCaseSensitiveOption={true}
        />
      );

      expect(screen.getByLabelText(/case sensitive/i)).toBeInTheDocument();
    });

    it('hides case sensitive option for non-string conditions', () => {
      render(
        <ConditionEditor
          condition={{ type: 'quality_min', value: 720 }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
          showCaseSensitiveOption={true}
        />
      );

      expect(screen.queryByLabelText(/case sensitive/i)).not.toBeInTheDocument();
    });
  });

  describe('readonly mode', () => {
    it('disables all inputs when readonly', () => {
      const { container } = render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains', value: 'ESPN' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
          readonly={true}
        />
      );

      expect(screen.getByRole('textbox')).toBeDisabled();
      // CustomSelect triggers should be disabled
      const selectTriggers = container.querySelectorAll('.custom-select-trigger');
      selectTriggers.forEach(trigger => expect(trigger).toBeDisabled());
    });

    it('hides remove button when readonly', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains', value: 'ESPN' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
          readonly={true}
        />
      );

      expect(screen.queryByRole('button', { name: /remove/i })).not.toBeInTheDocument();
    });
  });

  describe('accessibility', () => {
    it('has accessible label for value input', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains', value: '' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      expect(screen.getByLabelText(/value/i)).toBeInTheDocument();
    });

    it('shows validation errors with aria-describedby', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains', value: '' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
          showValidation={true}
        />
      );

      const input = screen.getByRole('textbox');
      const describedBy = input.getAttribute('aria-describedby');
      expect(describedBy).toBeTruthy();
    });

    it('marks required fields with aria-required', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains', value: '' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
        />
      );

      const input = screen.getByRole('textbox');
      expect(input).toHaveAttribute('aria-required', 'true');
    });
  });

  describe('reorder controls', () => {
    it('shows reorder controls when orderNumber and totalItems are provided', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains', value: 'ESPN' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
          orderNumber={1}
          totalItems={3}
        />
      );

      expect(screen.getByTestId('reorder-controls')).toBeInTheDocument();
      expect(screen.getByTestId('order-number')).toBeInTheDocument();
    });

    it('hides reorder controls when totalItems is 1 or less', () => {
      render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains', value: 'ESPN' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
          orderNumber={1}
          totalItems={1}
        />
      );

      expect(screen.queryByTestId('reorder-controls')).not.toBeInTheDocument();
    });
  });

  describe('compact mode', () => {
    it('renders in compact layout when specified', () => {
      const { container } = render(
        <ConditionEditor
          condition={{ type: 'stream_name_contains', value: 'ESPN' }}
          onChange={vi.fn()}
          onRemove={vi.fn()}
          compact={true}
        />
      );

      expect(container.firstChild).toHaveClass('compact');
    });
  });
});
