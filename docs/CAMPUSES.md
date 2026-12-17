# Campuses

One connector can serve several campuses, each with its own Canvas, the way
a vendor's hosted service does. The campus that runs it, the **home
campus**, is the one `.env` describes. It invites the others, and each one
joins from its own Canvas with Canvas's Dynamic Registration. Every campus
keeps its own data, settings and administrators.

This is off by default (`MULTI_CAMPUS=false`): a connector serves its home
campus only, as [CANVAS_SETUP.md](CANVAS_SETUP.md) sets it up.

## What is a campus's own, and what is shared

| A campus's own | Shared by every campus |
|---|---|
| Its LTI keys in its Canvas (the course tool, and the admin tool if it adds one) | The connector's address and its signing key (`/lti/jwks`) |
| Its Canvas API key, which instructors authorize | The Iris that converts documents, and its AI provider, unless the operator gives a campus an Iris of its own |
| Its documents, Canvas tokens, disclaimer acceptances and audit log | The operator: the people in `SERVICE_OPERATORS` |
| Its settings, course spending caps and administrators, on its own admin page | |

A campus never sees another's documents or settings, and a person signed in
at one campus has no access at another, even when the course numbers are
the same.

## Before you invite anyone

These are decisions for the institutions, not settings:

- **Data.** Another campus's course documents go through your server and
  the shared Iris: by default the public Iris, where anyone can read what it
  converted, or an Iris you run and its AI provider. Put an agreement in
  place first that says who processes what, for how long, and under which
  privacy rules. Each campus's disclaimer tells its instructors where their
  documents go: the public Iris, or the Iris your campus runs (named with
  `CAMPUS_NAME`).
- **Cost.** The public Iris takes no account, so nothing is billed to you.
  With an Iris you run, conversions are billed to your AI provider account.
  Either way, a monthly cap for each campus limits how much it converts, and
  a campus can have an Iris of its own.
- **Support.** Decide who answers a campus's instructors when something
  goes wrong.

## Turning it on

In `.env`:

```
MULTI_CAMPUS=true
CAMPUS_NAME=Your Campus
# Canvas user IDs on your campus who run the service; blank means TOOL_ADMINS.
SERVICE_OPERATORS=
```

Restart the connector. The home campus works as before, and its data stays
where it was.

## Inviting a campus

1. Open Equalify Iris administration on your campus. As an operator you see
   **Campuses** at the end of the page.
2. Under **Invites**, enter the campus's name and its Canvas address, such
   as `https://school.instructure.com`, and choose **Create invite**. The
   short name names the campus in the server's records; left blank, it
   comes from the name.
3. Send the invite's link to a Canvas administrator at that campus.

An invite works only from the Canvas it names, for `CAMPUS_INVITE_DAYS`
(14 by default). **Revoke** ends it at once.

## What the campus's administrator does

Opened in a browser, the invite's link lists these steps with the
connector's own addresses filled in. Each follows one of Instructure's
guides:

1. **Create the Canvas API key**
   ([How do I add a developer API key for an account?](https://community.instructure.com/en/kb/articles/661519-how-do-i-add-a-developer-api-key-for-an-account)),
   with the redirect URI `https://<connector>/canvas/oauth/callback` and the
   scopes in [CANVAS_SETUP.md](CANVAS_SETUP.md#3-the-api-key). Turn it on and
   keep its client ID and key.
2. **Register Equalify Iris** from **Install a New App** in Canvas Apps,
   with Dynamic Registration as the install method
   ([How do I add an app using Dynamic Registration in Canvas Apps?](https://community.instructure.com/en/kb/articles/661489-how-do-i-add-an-app-using-dynamic-registration-in-canvas-apps)):
   the Dynamic Registration URL is the invite's link. In the form that
   opens inside Canvas, enter the API key's client ID and key, then
   **Register Equalify Iris**. Canvas shows the app's settings; review them
   and choose **Install App**. Developer Keys also takes the link, but
   Canvas leaves a registration made there pending, out of Canvas Apps.
3. **Choose where it works**, on the app's Availability and Exceptions tab:
   Canvas installs it as not available
   ([How do I manage app availability and exceptions in Canvas Apps?](https://community.instructure.com/en/kb/articles/664271-how-do-i-manage-app-availability-and-exceptions-in-canvas-apps)).
4. Optionally, register the invite's link followed by `/admin` the same
   way, to put Iris administration in the root account's Admin menu.
   Without it, root account administrators open it from Equalify Iris in a
   course.
5. Optionally, add the theme script for the links beside PDFs in Files, as
   in [CANVAS_SETUP.md](CANVAS_SETUP.md#5-the-theme-script).

Registering adds what the home campus's key has: Equalify Iris in course
navigation, the editor button, privacy level public and the same custom
fields. It asks for no LTI Advantage scopes. The campus's administrator can
also enter or replace the API key later, on their Iris administration page.

## Running the campuses

Each campus has a card under **Campuses**, with:

- **Status.** A paused campus converts nothing new: its watcher and bridge
  stop, instructors who open Equalify Iris are told it is paused, and
  documents already published stay where they are. Its administrators can
  still open their admin page.
- **Monthly cap for the campus**, in dollars. Every document's estimated
  cost counts against it as well as against its course's cap, and a
  document that would go over waits until next month. It counts what
  `IRIS_ESTIMATED_COST_PER_PAGE_CENTS` estimates, corrected to what Iris
  reports when token prices are set (`IRIS_PRICE_*`).
- **Iris address and token**, for a campus with an Iris of its own. Blank
  means the shared Iris. Moving a campus from one to the other changes its
  disclaimer, so its instructors accept it again.
- **Other addresses of its Canvas**, for a campus whose people reach Canvas
  at its own domain too.
- A note for yourself.

Each change goes in that campus's change log, which its administrators see.

## How their data is kept apart

- Every Redis key of a campus's data is under its own prefix: the home
  campus's under `eq-pdf:`, as before, another's under `eq-pdf:c:<slug>:`
  ([OPERATIONS.md](OPERATIONS.md#what-is-stored)).
- Each request and each worker pass works for one campus, and code that
  runs without one fails rather than guessing
  ([ARCHITECTURE.md](ARCHITECTURE.md#campuses)).
- A launch belongs to the campus whose key it was issued for, checked
  against that campus's Canvas.
- A session answers only to its own campus's Canvas and the connector's own
  pages; a request carrying it from another Canvas is refused.
- A document's job id starts with its campus (`<slug>.<uuid>`), so the
  links in its Canvas pages open it from the right campus.

## Trying it in Canvas beta

An invite for a school's beta Canvas, such as
`https://school.beta.instructure.com`, registers a campus of its own there:
a safe way to try the flow before production. Your own campus's beta works
too: while a campus registered from it exists, the links beside PDFs in
that beta Canvas's Files show that campus's documents, not the home
campus's. Canvas copies production over beta at each refresh, which removes
the registration; then remove the campus as below.

## Removing a campus

Pause it, and ask its administrator to delete its Equalify Iris developer
keys in their Canvas: the API key and the registrations. Its data stays in Redis until you remove it: every key under
`eq-pdf:c:<slug>:`, its record `eq-pdf:svc:campus:<slug>`, and its slug in
`eq-pdf:svc:campuses`. Its tagged PDFs are in the `connector-data` volume,
in folders named after its job ids. Iris keeps its sessions until its own
retention deletes them.
