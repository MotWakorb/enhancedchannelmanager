# User Management

> **Admin only.** This destination only appears in the Settings navigation for administrators; it does not render for non-admin operators.

User Management, under **Administration** in the Settings navigation, lists
every user account (username, email, sign-in provider, status, and role)
with Edit and Delete actions per row, plus a summary of active vs. inactive
accounts.

## Common tasks

### Create a user account

Account creation on this page requires **local authentication** to be
enabled first. See [Authentication](authentication.md).

1. Go to **Settings → User Management**.
2. Create the new account, setting its username, role, and initial
   password.

**Result:** The new account appears in the list with status Active, and
the active-account count increases by one.

### Change a user's role

1. Go to **Settings → User Management**.
2. Click **Edit** on the user's row.
3. Change their role.
4. Save.

**Result:** The Role column for that user updates immediately, and their
permissions change on their next request.

### What each role can do

ECM is run by administrators. When authentication is on, anything that
changes what every user shares needs the **Admin** role. That covers:

- every setting, theme and date format included;
- channels, channel groups and channel profiles;
- stream profiles, M3U accounts and EPG sources, including refreshes and
  Schedules Direct lineups;
- scheduled tasks: editing, scheduling, **Run Now** and **Cancel**;
- stopping a playing channel or disconnecting a viewer in **Stats**;
- clearing probe results and removing struck-out streams;
- starting, pausing, resuming, cancelling or resetting a stream probe, and
  hiding probe failures;
- recalculating channel popularity and clearing ECM's cached data;
- adding, deleting and marking notifications read. Every user shares one
  notification list, so marking one read marks it read for everyone;
- backups, restores, users and authentication.

A signed-in user without the Admin role can still look around. They can
open every page and read what is there, and change their own password and
profile. Controls they can't use are disabled,
and pages that are entirely shared show a notice such as "Only an
administrator can change these settings."

If one of these actions is attempted anyway, ECM refuses it with a message
that names what was refused, for example "Only an administrator can change
EPG sources. Nothing was changed. Ask an ECM administrator to do it."

With authentication off there are no accounts, so everyone can do
everything.

### Deactivate a user without deleting their account

1. Go to **Settings → User Management**.
2. Click **Edit** on the user's row.
3. Set their status to inactive.
4. Save.

**Result:** The user's Status shows inactive and they can no longer sign
in, but their account (and any history tied to it) is preserved. Use
**Delete** instead only if you actually want the account gone.

### Delete a user account

1. Go to **Settings → User Management**.
2. Click **Delete** on the user's row.
3. In the **Delete User** dialog, type the user's username exactly as shown,
   then click **Delete user**. The button stays disabled until the text
   matches. **Cancel** or Escape closes the dialog without deleting anything.

**Result:** The account is removed from the list and can no longer sign in.
Deletion cannot be undone.

You can't deactivate or delete the account you're currently signed in with.
ECM disables both actions on your own row so you can't accidentally lock
yourself out.

## Going deeper

- [Authentication](authentication.md): enabling local authentication, which User Management account creation depends on.
- [Linked Accounts](linked-accounts.md): how an individual operator links an external identity to their own account.
