# LuxSwirl Design System

This document defines the visual design standards for ALL UI components in LuxSwirl.

## 0. DESIGN TOKENS AND THE MACRO LIBRARY

A page takes its fields, buttons, links and page parts from the macro library (`apps/backend/app/templates/web/macros/library/`), and the library draws with the tokens below and nothing else. Each token is a variable of `apps/backend/app/static/css/input.css` (`--color-surface`, as "R G B"), named in `tailwind.config.js` (`bg-surface`, `text-fg-muted`) and declared in `.luxarch.toml`. A color is changed there, once. Settings > Components shows every macro.

| Token           | Value     | What it is for, and why                                                                                          |
| --------------- | --------- | ---------------------------------------------------------------------------------------------------------------- |
| `canvas`        | `#0f172a` | The page behind everything, the darkest surface: depth is told by lighter surfaces, since a shadow does not show |
| `surface`       | `#1e293b` | A card, a panel, the sidebar                                                                                     |
| `surface-2`     | `#334155` | A field, a table's head, the current link                                                                        |
| `surface-muted` | `#475569` | The tint of what is off or unknown                                                                               |
| `border`        | `#334155` | Every line                                                                                                       |
| `fg`            | `#f1f5f9` | Text: 13.4:1 on a card                                                                                           |
| `fg-muted`      | `#cbd5e1` | Quieter text and links at rest: 9.9:1                                                                            |
| `fg-subtle`     | `#a1afc2` | Help text: 6.6:1 on a card, 4.6:1 on `surface-2`. No text is darker than this                                    |
| `accent`        | `#0369a1` | The main button's fill                                                                                           |
| `accent-fg`     | `#ffffff` | The text on it: 5.9:1                                                                                            |
| `accent-text`   | `#38bdf8` | A link, the current page: `accent` itself is too dark to read as text                                            |
| `focus`         | `#0ea5e9` | The outline of what the keyboard is on, and a ticked box: 5.3:1 on a card                                        |
| `success`       | `#4ade80` | The text and border of a button that turns something on                                                          |
| `warning`       | `#fde047` | The same of one to be careful with, and text that asks for attention                                             |
| `danger`        | `#dc2626` | The fill of a delete button                                                                                      |
| `danger-fg`     | `#ffffff` | The text on it: 4.8:1                                                                                            |
| `danger-text`   | `#f87171` | Error text and the mark of a required field: 5.3:1, where `danger` as text would be under the 4.5:1 of WCAG AA   |

The neutrals are one family, slate. A raw hue (`text-red-400`) belongs in a macro, which names what it means; a page never writes one. Pages that are not on the library yet use the same variables by older names (`dark-bg-secondary` is `surface`, `dark-text-muted` is `fg-subtle`), and the older macros (`macros/buttons.html`, `macros/form_fields.html`).

Macros of our own that add something call the library: `macros/actions.html` (a row's small buttons, and the two-click ones), `macros/choices.html` (radio buttons and a checkbox as cards), `macros/icons.html`.

______________________________________________________________________

## 1. STATUS INDICATORS (Up/Down/Success/Error/etc)

**Standard Pattern:** Transparent background with colored border, medium rounded corners, NO ICONS

**Base Classes:**

```html
<span class="px-2 py-1 text-xs font-medium rounded-md bg-{color}-600/20 text-{color}-400 border border-{color}-600/30">
    Status Text
</span>
```

**Current Implementation:**

- **Up/Success**: `bg-green-600/20 text-green-400 border border-green-600/30`
- **Down/Error**: `bg-red-600/20 text-red-400 border border-red-600/30`
- **Unknown**: `bg-gray-600/20 text-gray-400 border border-gray-600/30`

**Key Features:**

- Transparent background (20% opacity)
- Colored text (400 shade)
- Border with 30% opacity
- Medium rounded corners (`rounded-md`)
- Text only - NO icons (removed checkmarks and X's)
- Small padding (`px-2 py-1`)
- Extra small text (`text-xs font-medium`)

**Reference Implementation:** `apps/backend/app/web/templates/macros/status.html` (`status_badge` macro). The base `badge` macro it builds on lives in `apps/backend/app/web/templates/macros/badges.html`.

______________________________________________________________________

## 2. TAGS (Agent tags, Check tags, etc)

**Standard Pattern:** Monospace font, transparent background (10% opacity), colored border, small rounded corners

**Base Classes:**

```html
<span class="px-2 py-0.5 text-xs font-mono rounded bg-{color}-600/10 text-{color}-300 border border-{color}-600/30">
    tag_name
</span>
```

**Current Implementation (Color-coded by type):**

- **Agent Tags**: `bg-blue-600/10 text-blue-300 border border-blue-600/30`
- **Check Tags**: `bg-green-600/10 text-green-300 border border-green-600/30`

**Key Features:**

- More transparent background than status badges (10% vs 20% opacity)
- Monospace font (`font-mono`) for technical/code-like appearance
- Colored text (300 shade - lighter than status badges)
- Border with 30% opacity
- Small rounded corners (`rounded`)
- Tighter vertical padding (`py-0.5` vs `py-1` for status badges)
- Extra small text (`text-xs`)
- Different colors by type (Agent=blue, Check=green)

**Hover States (for clickable tags):**

```html
<!-- Example from tag browser buttons -->
<button class="px-2 py-0.5 text-xs font-mono bg-blue-600/10 hover:bg-blue-600/20 text-blue-300 border border-blue-600/40 rounded transition-colors">
    tag_name
</button>
```

**Reference Implementation:**

- Display: `partials/status_table.html`
- Interactive: `panels/agents/fields/tags.html`

______________________________________________________________________

## 3. NOTIFICATION STATUS (Sent/Failed/Rate Limited/etc)

**Standard Pattern:** Matches status indicators exactly (Section 1)

**Current Implementation:**

- Same as status indicators - transparent background with colored border
- See Section 1 for complete pattern
- Examples: "Sent" (green), "Failed" (red), "Rate Limited" (yellow)

**Reference Implementation:** `pages/notification_logs.html` (notification status column)

______________________________________________________________________

## 4. CHECK TYPE BADGES (ping, http, tcp, etc)

**Standard Pattern:** Gray solid background, no border, medium rounded corners

**Base Classes:**

```html
<span class="px-2 py-1 text-xs font-medium rounded-md bg-dark-bg-tertiary text-dark-text-secondary">
    ping
</span>
```

**Current Implementation:**

- Solid gray background (`bg-dark-bg-tertiary`)
- Muted text color (`text-dark-text-secondary`)
- Medium rounded corners (`rounded-md`)
- Same padding as status badges (`px-2 py-1`)
- NO border (different from status badges and tags)
- All check types use the same gray color (not color-coded)

**Examples:**

- `ping`, `http`, `tcp`, `dns`, `json`, `mysql`, `postgres`, `synthetic`

**Note:** Different from status badges - check types are neutral/informational, not indicating success/failure, so they use consistent gray styling.

**Reference Implementation:** `apps/backend/app/web/templates/macros/badges.html` (`check_type_badge` macro)

______________________________________________________________________

## 5. ROLE BADGES (Admin/Editor/Viewer)

**Standard Pattern:** Same as status indicators, but with role-specific colors

**Base Classes:**

```html
<span class="px-2 py-1 text-xs font-medium rounded-md bg-{color}-600/20 text-{color}-400 border border-{color}-600/30">
    Role Name
</span>
```

**Current Implementation (Color-coded by role):**

- **Admin**: `bg-purple-600/20 text-purple-400 border border-purple-600/30`
- **Editor**: `bg-blue-600/20 text-blue-400 border border-blue-600/30`
- **Viewer**: `bg-gray-600/20 text-gray-400 border border-gray-600/30`

**Key Features:**

- Identical structure to status indicators (Section 1)
- Transparent background (20% opacity)
- Colored text (400 shade)
- Border with 30% opacity
- Medium rounded corners (`rounded-md`)
- Color-coded by role for visual hierarchy
- Purple for highest privilege (Admin), gray for lowest (Viewer)

**Reference Implementation:** `pages/settings/users.html`

______________________________________________________________________

## 6. ICON BUTTONS

**Standard Pattern:** Square buttons with opacity states (from network scan jobs)

**Base Pattern:**

```html
<button class="p-1.5 bg-blue-600/20 hover:bg-blue-600/30 text-blue-300 rounded border border-blue-600/30 transition-colors">
    <svg class="w-3 h-3">...</svg>
</button>
```

**Disabled State (slightly opaque):**

```html
<button class="p-1.5 bg-blue-600/20 hover:bg-blue-600/30 text-blue-300 rounded border border-blue-600/30 transition-colors opacity-30 cursor-not-allowed" disabled>
    <svg class="w-3 h-3">...</svg>
</button>
```

**Key Classes:**

- `p-1.5` - Square padding
- `bg-{color}-600/20` - Transparent colored background
- `hover:bg-{color}-600/30` - Slightly darker on hover
- `text-{color}-300` - Icon color
- `rounded` - Small rounded corners
- `border border-{color}-600/30` - Colored border matching background
- `transition-colors` - Smooth color transitions
- **Disabled:** `opacity-30 cursor-not-allowed` - Semi-transparent when not clickable
- **Enabled:** Full opacity (default) - Bright and clickable

**Color Variants (by action type):**

- **Blue (Edit)**: `bg-blue-600/20 text-blue-300 border-blue-600/30`
- **Green (View)**: `bg-green-600/20 text-green-300 border-green-600/30`
- **Red (Delete)**: `bg-red-600/20 text-red-300 border-red-600/30` *(see Delete Button Pattern below)*
- **Yellow (Cancel)**: `bg-yellow-600/20 text-yellow-300 border-yellow-600/30`
- **Purple (Clone/Manage)**: `bg-purple-600/20 text-purple-300 border-purple-600/30`
- **Orange (Reset)**: `bg-orange-600/20 text-orange-300 border-orange-600/30`

**Delete Button Pattern (Red with Pulsing Confirmation):**

Red delete buttons use a special double-click pattern with visual feedback:

```html
{# A red icon button: armed (pulsing) on the first click, sent on the second #}
{{ delete_icon_button(delete_url=key.urls.delete, target_id='key-' ~ key.id) }}

{# Any confirmed action, any colour #}
{{ confirm_action_btn(icon_svg=reset_svg, color='orange', title='Reset', hx_post=item.urls.reset, hx_target='#row-' ~ item.id, hx_swap='outerHTML') }}
```

**Delete Button States:**

- **Idle**: `bg-red-600/20 hover:bg-red-600/30` - Normal appearance
- **First Click (Waiting)**: `bg-red-600/50 hover:bg-red-600/60 scale-110 animate-pulse shadow-lg shadow-red-500/50` - **Pulsing with glowing halo**
- **Second Click (Executing)**: `opacity-50 cursor-not-allowed` - Disabled loading state
- **Timeout**: Reverts to idle after 3 seconds (the macro's `timeout`) if no second click

**Key Features:**

- NO browser `confirm()` dialogs
- Visual feedback via pulsing glow with "light leak" shadow halo on first click
- 3-second timeout window for confirmation
- Smooth animations and state transitions
- Glowing shadow creates dramatic attention-grabbing effect
- Consistent with double-click pattern (Section 11)

**Implementation:** the `confirm_action_btn` macro in `apps/backend/app/templates/web/macros/buttons.html` (Alpine state on the button; `sendConfirmedAction` sends the request on the second click)

**Example (Network Scan Jobs):**

```html
<!-- Enabled - Full color, clickable -->
<button class="p-1.5 bg-blue-600/20 hover:bg-blue-600/30 text-blue-300 rounded border border-blue-600/30 transition-colors"
        hx-post="/jobs/network-scan/create" hx-vals='{"ip": "192.168.1.1"}'>
    <svg class="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24">
        <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 4v16m8-8H4"/>
    </svg>
</button>

<!-- Disabled - Opaque, not clickable -->
<button class="p-1.5 bg-blue-600/20 hover:bg-blue-600/30 text-blue-300 rounded border border-blue-600/30 transition-colors opacity-30 cursor-not-allowed"
        disabled>
    <svg class="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24">
        <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 4v16m8-8H4"/>
    </svg>
</button>
```

**Reference Implementation:** `apps/backend/app/web/templates/partials/jobs/network_scan_detail.html`

______________________________________________________________________

## 7. BUTTON STYLES

**Standard Pattern:** Medium rounded corners with colored backgrounds

**Base Classes:**

```html
<button class="btn btn-{variant}">Button Text</button>
```

**Current Implementation:**

```css
/* Base button */
.btn {
  @apply inline-flex items-center justify-center px-4 py-2 rounded-md font-medium
         transition-colors duration-200 focus:outline-none focus:ring-2
         focus:ring-offset-2 focus:ring-offset-dark-bg-primary;
}

/* Variants */
.btn-primary   /* Blue - primary actions */
  @apply bg-brand-600 text-white hover:bg-brand-700 focus:ring-brand-500;

.btn-secondary /* Gray - secondary actions */
  @apply bg-dark-bg-tertiary text-dark-text-primary hover:bg-slate-600 focus:ring-slate-500;

.btn-danger    /* Red - destructive actions */
  @apply bg-status-error text-white hover:bg-red-700 focus:ring-red-500;

/* Sizes */
.btn-sm  /* Small: px-3 py-1.5 text-sm */
.btn-xs  /* Extra Small: px-2 py-1 text-xs */
```

**Key Features:**

- Medium rounded corners (`rounded-md`)
- Focus ring with offset for accessibility
- 200ms color transitions
- Icon support via inline flex
- Size variants for different contexts

**Reference Implementation:** `apps/backend/app/static/css/input.css`

______________________________________________________________________

## 8. CARD CORNERS

**Standard Pattern:** Large rounded corners on all cards

**Base Classes:**

```css
.card {
  @apply bg-dark-bg-secondary border border-dark-border rounded-lg shadow-sm;
}
```

**Current Implementation:**

- All cards use `rounded-lg` (larger radius than buttons)
- Shadow: `shadow-sm` for subtle depth
- Border: `border-dark-border` for definition
- Background: `bg-dark-bg-secondary`

**Variant:**

```css
.card-hover {
  @apply card transition-all duration-200 hover:shadow-md hover:border-brand-500/50;
}
```

**Reference Implementation:** `apps/backend/app/static/css/input.css`

______________________________________________________________________

## 9. TABLE STYLES

**Standard Pattern:** Consistent padding, hover effects, gray header background

**Base Classes:**

```css
.table {
  @apply w-full border-collapse;
}

.table thead {
  @apply bg-dark-bg-tertiary;
}

.table th {
  @apply px-6 py-3 text-left text-xs font-medium text-dark-text-secondary
         uppercase tracking-wider;
}

.table td {
  @apply px-6 py-4 text-sm text-dark-text-primary border-t border-dark-border;
}

.table tbody tr {
  @apply transition-colors duration-150 hover:bg-dark-bg-tertiary/50 cursor-pointer;
}
```

**Key Features:**

- Headers: `px-6 py-3` with gray background, uppercase text
- Cells: `px-6 py-4` with top border for row separation
- Hover: Semi-transparent tertiary background (50% opacity)
- Cursor: Pointer on rows (indicates clickability)
- Transition: 150ms smooth color change
- NO striped rows (clean, modern look)

**Important:**

- ALWAYS use `class="table"` on table element
- NO hardcoded classes on `<thead>`, `<tbody>`, `<th>`, or `<td>`
- CSS handles all styling automatically
- Only add width/alignment classes when needed (e.g., `class="w-12"`)

**Reference Implementation:** `apps/backend/app/static/css/input.css`

______________________________________________________________________

## 10. SIDE PANELS (Not Modals)

**Standard Pattern:** Slide-out panels from the right side of the screen

**Base Structure:**

```css
#side-panel {
  @apply fixed right-0 top-0 h-screen z-40 transition-transform duration-300;
}

#side-panel.hidden {
  @apply translate-x-full;
}
```

**Key Features:**

- Fixed positioning on right edge
- Full screen height
- High z-index (40) to overlay content
- 300ms slide animation using `translate-x-full`
- Panels used for: check details, agent edit, user edit, job details

**Pattern:**

```html
<div id="side-panel" class="hidden">
    <!-- Panel content slides in from right when 'hidden' class removed -->
    <div class="w-[600px] bg-dark-bg-secondary h-full shadow-2xl">
        <!-- Panel header with close button -->
        <button data-close-panel>Close</button>

        <!-- Panel content -->
    </div>
</div>
```

**Important:**

- Use side panels, NOT browser modals/dialogs
- No `confirm()` or `alert()` - use HTMX responses or double-click pattern instead

**Reference Implementation:** `apps/backend/app/static/css/input.css`

______________________________________________________________________

## 11. DOUBLE-CLICK DELETE CONFIRMATION

**Standard Pattern:** Click counter with 3-second timeout and pulsing glow feedback

**Purpose:** Replace browser `confirm()` dialogs with smooth, visual UX

**Implementation Pattern:** the `confirm_action_btn` macro (`apps/backend/app/templates/web/macros/buttons.html`) keeps the armed state in Alpine (`x-data="{ confirm: false }"`): the first click arms it and starts the timeout, the second calls `sendConfirmedAction` (`apps/backend/app/static/js/app.js`), which sends the request the button's `data-ajax-*` attributes describe. `delete_icon_button` is the red delete form of it. No handler is written inline: the CSP refuses `on*=` attributes.

**Key Features:**

- **3-second timeout** (`timeout=3000`) (not 300ms) - gives user time to see feedback
- **Pulsing glow feedback** on first click (`animate-pulse` + `scale-110` + brighter red + `shadow-lg shadow-red-500/50`)
- **"Light leak" effect** - Glowing red halo around button creates dramatic visual attention
- Visual state progression: Idle → Pulsing with glow (waiting) → Loading (executing)
- No browser dialogs - smooth in-app experience
- Per-button state in Alpine
- Automatic cleanup on completion

**Visual Feedback States:**

1. **Idle**: Normal red button appearance
1. **First Click**: Brighter red + scale up + **pulsing animation + glowing shadow halo**
1. **Second Click**: Disabled state with opacity (glow removed)
1. **Timeout**: Reverts to idle if no second click

**Current Status:**

- ✅ **Fully Implemented**: All delete buttons use this pattern
- ✅ Pulsing glow feedback on all delete confirmations
- ✅ NO browser `confirm()` dialogs anywhere

**Browser Confirms to Remove:**

```html
<!-- OLD - Browser modal -->
<button hx-confirm="Are you sure?">Delete</button>
<form onsubmit="return confirm('Are you sure?')">

<!-- NEW - Double-click pattern with pulsing glow -->
{{ delete_icon_button(delete_url=item.urls.delete, target_id='item-' ~ item.id) }}
```

**Reference Implementation:** the `confirm_action_btn` macro in `apps/backend/app/templates/web/macros/buttons.html`

______________________________________________________________________

## 12. ACTION FEEDBACK

**Standard Pattern:** All user actions MUST have visible feedback

**Required Feedback Types:**

1. **Success actions**: Toast notification or inline success message
1. **Error actions**: Toast notification or inline error message
1. **Loading states**: Spinner, skeleton, or disabled button state
1. **Delete actions**: Use double-click pattern (Section 11) with visual feedback

**Toast Pattern:**

```javascript
// Show success toast
showToast('Check deleted successfully', 'success');

// Show error toast
showToast('Failed to delete check', 'error');

// Show loading state
button.disabled = true;
button.innerHTML = '<spinner> Deleting...';
```

______________________________________________________________________

## IMPLEMENTATION COMPLETE

All design patterns documented above represent the current LuxSwirl design system.

**Completed Sections:**

1. ✅ Status Indicators - Transparent with border, no icons
1. ✅ Tags - Monospace, color-coded (Agent=blue, Check=green)
1. ✅ Notification Status - Same as status indicators
1. ✅ Check Type Badges - Gray solid, no border
1. ✅ Role Badges - Color-coded (Admin=purple, Editor=blue, Viewer=gray)
1. ✅ Icon Buttons - Square with opacity states, color-coded by action
1. ✅ Button Styles - Primary, secondary, danger variants
1. ✅ Card Corners - rounded-lg on all cards
1. ✅ Table Styles - Consistent padding, hover effects
1. ✅ Side Panels - Slide-out from right (not modals)
1. ✅ Double-Click Delete - **Fully implemented with pulsing glow feedback**
1. ✅ Action Feedback - Toast notifications for settings save/reset

**Next Steps:**

1. Apply these patterns consistently across all new components
1. Continue using toast notifications for async actions
1. Maintain the square icon button pattern for all new action buttons
