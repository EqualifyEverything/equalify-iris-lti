/*
 * Equalify Iris for Canvas: theme JavaScript.
 *
 * Loads the overlay that puts an "Accessible HTML" link and a dial beside
 * each converted PDF in a course's Files, modules and pages. Set CONNECTOR
 * to your connector's address (its LTI_PUBLIC_URL), then add this file to
 * the theme's JavaScript file. README.md in this folder has the steps.
 */
(function () {
  "use strict";

  var CONNECTOR = "https://iris-canvas.example.edu";

  // Course pages only: the overlay has nothing to show anywhere else.
  if (!/^\/courses\/\d+/.test(window.location.pathname)) return;

  var script = document.createElement("script");
  script.src = CONNECTOR + "/panorama.js";
  script.async = true;
  document.head.appendChild(script);
})();
