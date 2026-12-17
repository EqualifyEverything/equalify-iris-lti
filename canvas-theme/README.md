# Canvas theme file

The tool works without this. It adds what students see beside each
converted PDF in a course's Files, modules and pages: an "Accessible HTML"
link, and a dial that opens the other formats. The overlay that draws them,
`panorama.js`, comes from your connector; the theme only loads it.

[equalify-iris.js](equalify-iris.js) goes in the theme's **JavaScript file**.
Set `CONNECTOR` in it to your connector's address, the `LTI_PUBLIC_URL` in
its `.env`. The theme needs no CSS: the overlay brings its own styles.

## Before you start

- Canvas takes theme JavaScript only after Canvas Support has turned on
  custom branding for the account.
- Instructure does not support custom JavaScript: it can break when Canvas
  changes, and the account's administrators look after it. Try it in your
  Canvas beta or test environment first.

## Add it to a theme

These steps follow Instructure's guide,
[How do I upload custom JavaScript and CSS files to an account?](https://community.instructure.com/en/kb/articles/661411-how-do-i-upload-custom-javascript-and-css-files-to-an-account)

1. In Canvas, open **Admin**, choose the account, then **Themes**.
2. Hover over the theme the account uses, under **My Themes**, and choose
   **Open in Theme Editor**.
3. Open the **Upload** tab.
4. Under **JavaScript file**: a theme holds one JavaScript file. If the
   theme has one already, download it with **View File**, add the contents
   of `equalify-iris.js` at the end, then remove the old file with the
   **Remove** icon and select the combined file. If it has none, select
   `equalify-iris.js`.
5. Choose **Preview Your Changes**, then **Save Theme** and **Apply theme**.

Leave the **Mobile app JavaScript file** alone: the overlay works with
Canvas in a browser, not inside the Canvas apps. Canvas in a phone's
browser uses the standard JavaScript file.

A theme applied to the account applies to its sub-accounts too. If a
sub-account has a theme of its own with its own files, check the overlay
there as well. It runs once on a page however many theme files load it.

## Check it

Publish a converted document in a course, then open the course's Files as
a student would (or with **Student View**). The PDF has a dial and an
"Accessible HTML" link beside it. If nothing shows, the browser's console
has messages that start with `[iris]`, and
[docs/TROUBLESHOOTING.md](../docs/TROUBLESHOOTING.md) helps tell problems
apart.

The connector serves `panorama.js` uncached, so a new version of the
connector reaches Canvas without a change to the theme.
