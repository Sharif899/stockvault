"use strict";
(function () {
  var base = "/api/platformops";

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function request(path, options) {
    var settings = options || {};
    settings.headers = { "Content-Type": "application/json" };
    settings.credentials = "same-origin";
    return fetch(base + path, settings).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (data) {
        if (!response.ok) {
          throw new Error(data.error || "Request failed with status " + response.status);
        }
        return data;
      });
    });
  }

  function card(label, value, note) {
    var box = el("div", "svp-card");
    box.appendChild(el("div", "svp-count", value));
    box.appendChild(el("div", "svp-label", label));
    if (note) box.appendChild(el("div", "svp-meta", note));
    return box;
  }

  function listCard(title, items, renderItem, emptyText) {
    var box = el("section", "svp-card");
    box.appendChild(el("h3", "", title));
    if (!items.length) {
      box.appendChild(el("p", "", emptyText));
      return box;
    }
    var list = el("ul");
    items.forEach(function (item) { list.appendChild(renderItem(item)); });
    box.appendChild(list);
    return box;
  }

  function row(title, meta, actionLabel, onAction) {
    var item = el("li");
    var text = el("div");
    text.appendChild(el("div", "", title));
    if (meta) text.appendChild(el("div", "svp-meta", meta));
    item.appendChild(text);
    if (actionLabel && onAction) {
      var button = el("button", "svp-quiet", actionLabel);
      button.type = "button";
      button.addEventListener("click", function () {
        button.disabled = true;
        onAction().catch(function () { button.disabled = false; });
      });
      item.appendChild(button);
    }
    return item;
  }

  function mount(target) {
    var root = typeof target === "string" ? document.querySelector(target) : target;
    if (!root) return Promise.reject(new Error("Mount element was not found"));
    root.classList.add("svp");
    root.textContent = "";
    root.appendChild(el("h2", "", "Platform operations"));
    root.appendChild(el("p", "", "Approvals, tasks, notifications, search and organisation health in one place."));
    var status = el("p", "svp-meta", "Loading platform summary");
    root.appendChild(status);

    var searchBox = el("div", "svp-search");
    var input = el("input");
    input.type = "search";
    input.placeholder = "Search products, customers, tasks and documents";
    input.setAttribute("aria-label", "Search the organisation");
    var searchButton = el("button", "", "Search");
    searchButton.type = "button";
    searchBox.appendChild(input);
    searchBox.appendChild(searchButton);
    root.appendChild(searchBox);
    var results = el("div");
    root.appendChild(results);
    var content = el("div");
    root.appendChild(content);

    function runSearch() {
      var query = input.value.trim();
      results.textContent = "";
      if (query.length < 2) {
        results.appendChild(el("p", "svp-warn", "Type at least two characters to search."));
        return;
      }
      request("/search?q=" + encodeURIComponent(query)).then(function (data) {
        results.appendChild(listCard("Search results", data.items, function (item) {
          return row(item.title, item.entity_type.replace(/_/g, " ") + " " + (item.subtitle || ""));
        }, "Nothing matched that search."));
      }).catch(function (error) {
        results.appendChild(el("p", "svp-error", error.message));
      });
    }
    searchButton.addEventListener("click", runSearch);
    input.addEventListener("keydown", function (event) {
      if (event.key === "Enter") runSearch();
    });

    function load() {
      return Promise.all([
        request("/dashboard"),
        request("/tasks?limit=8"),
        request("/notifications?unread=1&limit=8")
      ]).then(function (parts) {
        var dash = parts[0];
        var tasks = parts[1].items.filter(function (task) {
          return task.status !== "done" && task.status !== "cancelled";
        });
        var notes = parts[2].items;
        status.textContent = "Summary loaded";
        content.textContent = "";
        var grid = el("div", "svp-grid");
        grid.appendChild(card("Pending approvals", dash.approvals_pending,
          dash.approvals_overdue + " overdue"));
        grid.appendChild(card("Open tasks", dash.tasks_open,
          dash.tasks_overdue + " overdue"));
        grid.appendChild(card("Unread notifications", dash.notifications_unread,
          dash.mentions_unseen + " unseen mentions"));
        grid.appendChild(card("Quality issues", dash.quality_issues_open,
          dash.imports_waiting + " imports waiting"));
        grid.appendChild(card("Feature flags on", dash.feature_flags_enabled,
          "Usage today " + dash.usage_today));
        grid.appendChild(card("Documents issued", dash.documents_issued,
          dash.last_backup ? "Latest backup " + dash.last_backup.name : "No backup yet"));
        content.appendChild(grid);

        var columns = el("div", "svp-columns");
        columns.appendChild(listCard("Open tasks", tasks, function (task) {
          var meta = task.priority + " priority";
          if (task.due_at) meta += " due " + task.due_at;
          if (task.overdue) meta += " overdue";
          return row(task.title, meta, "Complete", function () {
            return request("/tasks/" + task.id, {
              method: "PATCH",
              body: JSON.stringify({ status: "done", version: task.version })
            }).then(load);
          });
        }, "No open tasks."));
        columns.appendChild(listCard("Unread notifications", notes, function (note) {
          return row(note.title, note.kind + " " + note.created_at, "Mark read", function () {
            return request("/notifications/" + note.id + "/read", {
              method: "POST", body: "{}"
            }).then(load);
          });
        }, "Inbox is clear."));
        columns.appendChild(listCard("Recent activity", dash.recent_activity || [],
          function (item) {
            return row(item.summary, (item.actor_name || "System") + " " + item.created_at);
          }, "No activity yet."));
        var settings = dash.settings || {};
        columns.appendChild(listCard("Organisation settings", [
          ["Timezone", settings.timezone],
          ["Invoice prefix", settings.invoice_prefix],
          ["Delivery prefix", settings.delivery_prefix],
          ["Purchase prefix", settings.purchase_prefix],
          ["Low stock threshold", settings.low_stock_threshold]
        ], function (pair) { return row(pair[0], pair[1]); }, "No settings loaded."));
        content.appendChild(columns);
      }).catch(function (error) {
        status.textContent = error.message;
        status.className = "svp-error";
      });
    }
    return load();
  }

  window.StockVaultPlatform = { mount: mount, request: request };
})();
