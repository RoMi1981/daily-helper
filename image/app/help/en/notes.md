# Notes — Help

Long-form notes with a monospace editor, in-note search and optional encryption.

## Creating a note

Click **+ New Note** and enter a **Subject** (required) and **Body**.

## Editing

Open a note and double-click the body, or click **Edit**. Double-clicking puts the cursor where you clicked; the **Edit** button uses the configured scroll position.  
The editor auto-saves when focus leaves the form.

## In-note search

Use the search bar at the top of the detail view to highlight matching terms. Navigate matches with **Enter** / **Shift+Enter**.

## Encryption

Check **Encrypt body** when creating or editing. The body is encrypted in the data repository with the app's own key, so nobody can read it there. The app itself shows it without asking for a password. Requires a `SECRET_KEY` environment variable to be set.

## Settings

Go to **Settings → Notes** to configure:

- **Scroll position** — where the cursor lands when opening a note (start / end); a double-click on the body overrides this and goes to the clicked spot
- **Line numbers** — toggle the line-number gutter in the editor
