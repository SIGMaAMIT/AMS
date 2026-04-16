(function () {
  if (!("serviceWorker" in navigator)) return;
  window.addEventListener("load", function () {
    navigator.serviceWorker.register("/service-worker.js").catch(function (err) {
      console.error("Service worker registration failed:", err);
    });
  });
})();
