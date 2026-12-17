# Canvas setup

This page sets up the home campus, the one `.env` describes. Other
campuses, if the connector serves any, join from their own Canvas by invite
([CAMPUSES.md](CAMPUSES.md)).

The Canvas side takes two developer keys, one app install and, for the
links in Files, a line in the theme's JavaScript. A third key and a second
install add the admin page to Canvas's Admin menu (see
[The admin page](#the-admin-page)). Each step follows one of
Instructure's own guides, linked where it applies; this page adds only the
values this tool needs.

Before you start:

- The connector is running at its public HTTPS address, `LTI_PUBLIC_URL` in
  `.env` (see [DEPLOY.md](DEPLOY.md)). Opening
  `https://<connector>/lti/config.json` in a browser shows the tool's
  configuration as JSON.
- You are an admin of the root account. Developer keys live there.

In the examples below the connector's address is
`https://iris-canvas.example.edu`; use yours.

## 1. The LTI key

This key is how Canvas launches the tool. Follow
[How do I configure an LTI key for an account?](https://guides.instructure.com/m/4214/l/1110178-how-do-i-configure-an-lti-key-for-an-account)
with these values:

| Field | Value |
|---|---|
| Key Name | Equalify Iris |
| Redirect URIs | `https://iris-canvas.example.edu/lti/launch` |
| Method | Enter URL |
| JSON URL | `https://iris-canvas.example.edu/lti/config.json` |

Save the key, then turn its state **On**. Its client ID, the number in the
Details column, goes in `.env` as `LTI_CLIENT_ID`.

What the configuration sets, so you know what you are approving (the JSON
format is described in Instructure's
[Configuring LTI Advantage Tools](https://developerdocs.instructure.com/services/canvas/external-tools/lti/file.lti_dev_key_config)):

- A course navigation link, **Equalify Iris**, for course members. It opens
  in a new tab.
- An editor button, for teachers, TAs, designers and Canvas
  administrators, that inserts links to tagged PDFs of published documents.
- Privacy level **public**: the launch carries the user's name and email.
  The audit log and the privacy decisions record who acted.
- Custom fields for the course id, the user's Canvas user ID and login ID,
  the school's Canvas host, and whether the user is a root account
  administrator.
- No LTI Advantage scopes. The tool uses none of those services.

## 2. Install the app

Follow
[How do I configure an external app for an account using a client ID?](https://guides.instructure.com/m/4214/l/1110273-how-do-i-configure-an-external-app-for-an-account-using-a-client-id)
with the LTI key's client ID. Install it in the account, or in the
sub-account, where the tool should be available.

After the install, the app's settings menu in the list of apps shows its
**Deployment Id**; in Canvas Apps, the app's **Availability and Exceptions**
tab shows it as **Deployment ID**. It goes in `.env` as `LTI_DEPLOYMENT_ID`.

The course navigation link is on by default. Before working in a course,
the connector checks that Canvas lists the app's link there
(`CANVAS_CHECK_AVAILABILITY`), so where Canvas's availability settings for the
app leave a course out, the connector leaves it alone too. To start with a
few courses, follow
[How do I manage app availability and exceptions in Canvas Apps?](https://community.instructure.com/en/kb/articles/664271-how-do-i-manage-app-availability-and-exceptions-in-canvas-apps):
set the app to Not Available, then add an exception for each course or
sub-account where it should work.

## 3. The API key

Instructors authorize the tool with this key, once each, and the connector
then works in Canvas as that instructor: it lists and reads files, writes
draft pages and uploads the HTML copies. Follow
[How do I add a developer API key for an account?](https://community.instructure.com/en/kb/articles/661519-how-do-i-add-a-developer-api-key-for-an-account)
with these values:

| Field | Value |
|---|---|
| Key Name | Equalify Iris (API) |
| Redirect URIs | `https://iris-canvas.example.edu/canvas/oauth/callback` |
| Enforce Scopes | On, with the endpoints below |

Choose the endpoints as
[How do I enable scoping for a developer API key in an account?](https://community.instructure.com/en/kb/articles/661520-how-do-i-enable-scoping-for-a-developer-api-key-in-an-account)
describes. These are every call the tool makes:

```
url:GET|/api/v1/courses/:id
url:GET|/api/v1/courses/:course_id/tabs
url:GET|/api/v1/courses/:course_id/files
url:POST|/api/v1/courses/:course_id/files
url:GET|/api/v1/courses/:course_id/folders
url:POST|/api/v1/courses/:course_id/folders
url:GET|/api/v1/folders/:id/files
url:GET|/api/v1/files/:id
url:PUT|/api/v1/files/:id
url:GET|/api/v1/courses/:course_id/modules
url:GET|/api/v1/courses/:course_id/modules/:module_id/items
url:GET|/api/v1/courses/:course_id/pages
url:POST|/api/v1/courses/:course_id/pages
url:GET|/api/v1/courses/:course_id/pages/:url_or_id
url:PUT|/api/v1/courses/:course_id/pages/:url_or_id
url:GET|/api/v1/courses/:course_id/discussion_topics
url:GET|/api/v1/courses/:course_id/assignments
url:GET|/api/v1/courses/:course_id/quizzes
```

Save the key and turn it **On**. Its client ID goes in `.env` as
`CANVAS_OAUTH_CLIENT_ID`, and the key itself (**Show Key**) as
`CANVAS_OAUTH_CLIENT_SECRET`. The authorization flow is Canvas's standard
OAuth2 flow, described in Instructure's
[OAuth2 documentation](https://developerdocs.instructure.com/services/canvas/oauth2/file.oauth).

## 4. Finish `.env`

For Canvas Cloud, the launch settings are the ones `.env.example` already
has:

```
LTI_ISSUER=https://canvas.instructure.com
LTI_AUTH_LOGIN_URL=https://sso.canvaslms.com/api/lti/authorize_redirect
LTI_JWKS_URL=https://sso.canvaslms.com/api/lti/security/jwks
```

`CANVAS_API_URL` is your school's Canvas address, such as
`https://yourschool.instructure.com`, or your own domain if Canvas runs on
one. Launches from your Canvas beta and test copies are accepted too
(`LTI_ACCEPT_CANVAS_BETA_TEST`). A Canvas you host yourself uses its own
host for the issuer and the two URLs.

Then restart and check:

```bash
docker compose up -d
docker compose run --rm connector python scripts/preflight.py
```

## 5. The theme script

The tool works without this step: instructors use it from the course
navigation, and the published pages work on their own. The theme script adds
what students see in Files, modules and pages: the "Accessible HTML" link
and a dial beside each converted PDF, with the other formats behind it.

Canvas only takes theme JavaScript once Canvas Support has turned on custom
branding for the account. Then follow
[How do I upload custom JavaScript and CSS files to an account?](https://community.instructure.com/en/kb/articles/661411-how-do-i-upload-custom-javascript-and-css-files-to-an-account)
and add these lines to the theme's JavaScript file:

```js
(function () {
  if (!/^\/courses\/\d+/.test(location.pathname)) return;
  var s = document.createElement("script");
  s.src = "https://iris-canvas.example.edu/panorama.js";
  s.async = true;
  document.head.appendChild(s);
})();
```

[canvas-theme/equalify-iris.js](../canvas-theme/equalify-iris.js) has these
lines as a file, and its folder's [README](../canvas-theme/README.md) walks
through the Theme Editor. A theme holds one JavaScript file, so add the
lines to the file the theme already has rather than uploading them alone.
The connector serves `panorama.js` uncached, so a new version reaches Canvas
without touching the theme again.

## 6. Try it

Use a course where the app is available.

1. As an instructor, open **Equalify Iris** from the course navigation.
   Accept the disclaimer, then authorize the tool in Canvas. Both happen
   once per instructor.
2. Upload a PDF to the course. With the public Iris, use one with nothing
   private in it.
3. On the tool's page, find the PDF under **Not converted**, select it and
   choose **Convert selected**. Or copy it into the course's "Iris - Convert
   to Accessible" folder in Files.
4. When it shows **Ready to review**, choose **Review**, read the notes,
   and choose **Approve & publish**.
5. In Files, the PDF now has an "Accessible HTML" link beside it (with the
   theme script), and its folder has an HTML copy.

## The admin page

It shows usage across courses (documents by state, pages converted,
spending this month), changes the settings that can change without a
restart, and lists who else can open it. Who can open it:

- Root account administrators in Canvas, always.
- The people added on the page itself, Canvas administrators or not, and
  the Canvas user IDs listed in `TOOL_ADMINS`. The page adds a person by
  either of two identifiers:
  - **Login ID**: the username the person signs in to Canvas with. Many
    schools call it a NetID or campus username.
  - **Canvas user ID**: the number at the end of the person's Canvas
    profile address, such as 12345 in `/users/12345`.

Root account administrators open it from **Admin** > **Equalify Iris**, the
link the admin key adds. Anyone else opens Equalify Iris in a course they
teach or design and chooses **Iris administration** at the top of the page.

### The admin key

The Admin menu link comes from a key of its own. Canvas shows a key's Admin
menu link only where its app is available, and the LTI key's app is often
available in a few courses only. The admin key has no course links, so it
can be available in the whole account.

1. Create it as in step 1, with these values:

   | Field | Value |
   |---|---|
   | Key Name | Equalify Iris admin |
   | Redirect URIs | `https://iris-canvas.example.edu/lti/launch` |
   | Method | Enter URL |
   | JSON URL | `https://iris-canvas.example.edu/lti/admin-config.json` |

   Save it and turn its state **On**. Its client ID goes in `.env` as
   `LTI_ADMIN_CLIENT_ID`.
2. Install it in the root account as in step 2, and leave it available
   there. Its **Deployment Id** goes in `.env` as `LTI_ADMIN_DEPLOYMENT_ID`.
   Its one link shows in the root account's Admin menu only, not in
   sub-accounts (`root_account_only`).
3. Restart the connector.

## Further reading from Instructure

- [Overview of an LTI launch](https://developerdocs.instructure.com/services/canvas/external-tools/lti/file.lti_launch_overview)
- [OAuth2 endpoints](https://developerdocs.instructure.com/services/canvas/oauth2/file.oauth_endpoints)
