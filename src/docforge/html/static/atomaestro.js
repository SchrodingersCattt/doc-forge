/* Shared offline host. Release offscreen WebGL contexts on long papers. */
(function () {
  "use strict";
  let sequence = 0;
  function mount(container, payload, select) {
    let viewer = null, disposed = false, observer, camera = payload.camera;
    const graph = document.createElement("div");
    // Plotly can emit a click at the end of a camera drag.
    let down, dragged = false;
    graph.addEventListener("pointerdown", e => {
      down = [e.clientX,e.clientY];
      dragged = false;
    }, true);
    graph.addEventListener("pointermove", e => {
      if (down && e.buttons && Math.hypot(e.clientX-down[0], e.clientY-down[1]) > 4) dragged = true;
    }, true);
    graph.id = "df-mattervis-" + (++sequence);
    graph.className = "df-mattervis";
    graph.style.cssText = "width:100%; height:100%";
    const toolbar = document.createElement("div");
    toolbar.style.cssText = "position:absolute;bottom:8px;left:8px;display:flex;gap:4px";
    container.style.position = "relative";
    container.replaceChildren(graph, toolbar);
    function button(label, title, action) {
      const control = document.createElement("button");
      control.type = "button";
      control.textContent = label;
      control.title = title;
      control.setAttribute("aria-label", title);
      control.addEventListener("click", action);
      toolbar.append(control);
    }
    function visible() {
      if (disposed || viewer) return;
      viewer = window.MatterVis.mount(graph, payload);
      const current = viewer;
      current.onSelect(point => {
        if (dragged || point.sourceIndex === null || current !== viewer) return;
        const sites = payload.figure.data[point.trace];
        const i = point.point;
        if (!sites || sites.customdata?.[i]?.[7] !== point.sourceIndex) return;
        select("atom[" + point.sourceIndex + "]", {
          element: sites.customdata[i][3], index: point.sourceIndex,
          x: sites.x[i], y: sites.y[i], z: sites.z[i], unit: "Å"
        });
      });
      current.ready.then(() => {
        if (viewer !== current) return;
        graph.on("plotly_relayout", event => {
          const c = event["scene.camera"];
          if (c && c.eye) camera = Object.assign({}, camera, {
            eye: c.eye, up: c.up, center: c.center
          });
        });
        if (camera !== payload.camera) return current.setCamera(camera);
      }).catch(() => {
        if (viewer === current) graph.textContent = "3D view unavailable. Check WebGL support.";
      });
    }
    function release() {
      const current = viewer;
      viewer = null;
      return current ? current.dispose() : Promise.resolve();
    }
    function set(next) {
      camera = next;
      return viewer ? viewer.setCamera(camera) : Promise.resolve();
    }
    function zoom(factor) {
      const eye = Object.fromEntries(Object.entries(camera.eye).map(([k, v]) => [k, v * factor]));
      const distance = Math.hypot(eye.x, eye.y, eye.z);
      if (distance > 0.1 && distance < 15) return set(Object.assign({}, camera, {eye: eye}));
    }
    const reset = () => set(payload.camera);
    button("+", "Zoom in", () => zoom(0.8));
    button("−", "Zoom out", () => zoom(1.25));
    button("Reset", "Reset view", reset);
    if (window.IntersectionObserver) {
      observer = new IntersectionObserver(entries => {
        for (const entry of entries) entry.isIntersecting ? visible() : release();
      }, {rootMargin: "120px"});
      observer.observe(container);
    } else visible();
    return {
      reset, zoom,
      resize() { return viewer ? viewer.resize() : Promise.resolve(); },
      dispose() {
        disposed = true;
        if (observer) observer.disconnect();
        graph.remove();
        toolbar.remove();
        return release();
      }
    };
  }
  window.DocForgeScene = {mount};
})();
