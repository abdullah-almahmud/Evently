# Evently Frontend Viva Study Guide

This guide is for finding and changing the words shown on Evently pages. You do
not need to learn the backend to handle simple frontend text-change questions.
Use the **`sun` branch** when studying: it is the updated version. The
`30percent` branch is not the version to prepare from.

## 1. Find the right branch and folder

Open the repository in your editor and confirm the branch is `sun`. If you are
cloning it for the first time:

```bash
git clone --branch sun https://github.com/abdullah-almahmud/Evently.git
```

If you already cloned it:

```bash
git switch sun
```

For frontend work, the important folder is:

```text
frontend/src/
```

Most page content is in `pages/`; shared parts of every page are in
`components/layout/`.

## 2. How to locate text during the viva

1. Note the page the faculty has opened and the exact words they want changed.
2. In your editor, use **Find in Files** (usually `Ctrl+Shift+F` on Windows/Linux
   or `Cmd+Shift+F` on macOS) and search for a distinctive part of that text.
3. Open the match under `frontend/src/`. Use the page map below to choose the
   right file if there are several matches.
4. Change only the visible words, save, and check the page if the app is running.

If the words are in the top navigation, footer, or brand, check the shared
layout files first. Those components are used by many pages, so one edit can
change the wording across the site.

## 3. Frontend map

| What you see | File to open |
|---|---|
| Routes and which page is displayed at each URL | `frontend/src/App.tsx` |
| Site header, navigation links, login buttons, account menu | `frontend/src/components/layout/Header.tsx` |
| Shared page wrapper and footer | `frontend/src/components/layout/Layout.tsx` |
| Home page / event listing (`/`) | `frontend/src/pages/events/EventListPage.tsx` |
| Event details (`/events/:id`) | `frontend/src/pages/events/EventDetailPage.tsx` |
| Login (`/auth/login`) | `frontend/src/pages/auth/LoginPage.tsx` |
| Registration (`/auth/register`) | `frontend/src/pages/auth/RegisterPage.tsx` |
| My bookings (`/my-bookings`) | `frontend/src/pages/tickets/MyBookingsPage.tsx` |
| My tickets (`/tickets`) | `frontend/src/pages/tickets/MyTicketsPage.tsx` |
| Profile (`/profile`) | `frontend/src/pages/profile/ProfilePage.tsx` |
| Organizer event list (`/organizer/events`) | `frontend/src/pages/organizer/OrganizerEventsPage.tsx` |
| Create event (`/organizer/events/create`) | `frontend/src/pages/organizer/CreateEventPage.tsx` |
| Edit event (`/organizer/events/:id/edit`) | `frontend/src/pages/organizer/EditEventPage.tsx` |
| Organizer venues (`/organizer/venues`) | `frontend/src/pages/organizer/VenuesPage.tsx` |
| Create venue (`/organizer/venues/create`) | `frontend/src/pages/organizer/CreateVenuePage.tsx` |
| Event analytics, staff, or volunteer applications | `frontend/src/pages/organizer/EventAnalyticsPage.tsx`, `EventStaffPage.tsx`, or `VolunteerApplicationsPage.tsx` |
| Staff event list or gate check-in | `frontend/src/pages/staff/StaffEventsPage.tsx` or `GateDashboardPage.tsx` |
| Admin dashboard, users, events, or organizer requests | `frontend/src/pages/admin/AdminDashboard.tsx`, `AdminUsersPage.tsx`, `AdminEventsPage.tsx`, or `OrganizerRequestsPage.tsx` |

The route-to-page mapping is in `App.tsx`. Page names in the table are relative
to `frontend/src/pages/` unless the full path is shown.

## 4. Recognize text in TSX (the markup used by these pages)

The frontend uses **React and TypeScript**. Page files ending in `.tsx` contain
HTML-like markup called JSX/TSX. For a text-only task, you usually only need to
recognize these patterns:

```tsx
<h1>Organizer Events</h1>
```

The visible heading is `Organizer Events`; changing the words does not require
changing the `<h1>` tag.

```tsx
<Button>Save Event</Button>
```

The button label is the text between the opening and closing tags.

```tsx
<Input placeholder="Enter event title" />
```

The placeholder is written as an attribute value. Change the quoted words, not
the `placeholder` attribute name.

```tsx
<Link to="/organizer/events">Manage Events</Link>
```

`Manage Events` is visible text. `to="/organizer/events"` is navigation behavior;
leave it alone when only asked to change the label.

You may also see dynamic values such as `{event.title}`, `{user.email}`, or
`{tier.name}`. These show data rather than fixed wording. Do not replace the
curly-brace expression with text unless the instruction specifically asks you
to change what data is displayed. A heading can combine both, for example:

```tsx
<h1>Welcome, {user.full_name}</h1>
```

Here, `Welcome, ` is fixed wording and `user.full_name` is a dynamic value.

## 5. Quick examples to practise

- Change **“Browse Events”** in the shared navigation: find it in
  `frontend/src/components/layout/Header.tsx`. There are desktop and mobile
  versions, so check whether both occurrences should be updated.
- Change **“Evently — Campus Event Management”** in the footer:
  `frontend/src/components/layout/Layout.tsx`.
- Change the home page’s main heading: start at
  `frontend/src/pages/events/EventListPage.tsx`.
- Change the organizer event page heading **“Organizer Events”**:
  `frontend/src/pages/organizer/OrganizerEventsPage.tsx`.
- Change an event form label or example placeholder: use
  `CreateEventPage.tsx` for a new event or `EditEventPage.tsx` for an existing
  one.

Before editing, search the exact words rather than guessing: a label may appear
in more than one place, and the same page can have desktop/mobile or empty/loading
states with different text.

## 6. What to learn (and what to skip)

Focus on:

- The route in `App.tsx` and its matching page file.
- Shared layout versus page-specific content.
- Finding literal wording in JSX text, labels, and placeholders.
- Telling fixed text from dynamic values inside `{...}`.
- Preserving tags, quotes, route paths, field names, and surrounding code when
  changing only words.

For this viva, you can skip backend files and do not need to understand API
requests, database models, authentication logic, or payment processing. You
also do not need to master TypeScript. Learn just enough to avoid editing the
code around the visible string.

## 7. A short study plan for tonight

1. **Orient yourself (15 minutes):** open `App.tsx` and trace the home page,
   login, event detail, and organizer event routes to their files.
2. **Practise finding text (25 minutes):** use Find in Files for one heading,
   one button, one placeholder, and one shared navigation label. Say the
   matching file path out loud before opening each result.
3. **Practise safe edits (25 minutes):** make a few temporary wording changes,
   save, inspect the result, then undo them. Practise changing only the text,
   not the JSX tags or values in braces.
4. **Mock viva (20 minutes):** have a teammate name a page and a text change.
   Find the file, point to the exact string, explain why it is there, then make
   the edit. Repeat with a shared header/footer and a page-specific heading.
5. **Final review (10 minutes):** review the map above and practise explaining:
   “`App.tsx` connects URLs to page components; page files contain page content;
   layout components are shared.”

If you can locate a visible string quickly, identify whether it is shared or
page-specific, and change only that string without breaking its JSX, you are
prepared for the text-editing part of the viva.
