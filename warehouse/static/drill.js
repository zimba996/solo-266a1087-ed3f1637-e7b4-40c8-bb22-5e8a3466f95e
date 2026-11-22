(function () {
  "use strict";

  var MAX_FILES = 5;

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    if (meta) return meta.content;
    var input = document.querySelector('input[name="csrf"]');
    return input ? input.value : "";
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function formatKg(grams) {
    var value = (Number(grams) || 0) / 1000;
    var text = String(value);
    if (text.indexOf(".") >= 0) {
      text = text.replace(/0+$/, "").replace(/\.$/, "");
    }
    return text === "" || text === "-0" ? "0" : text;
  }

  function signClass(grams) {
    if (grams < 0) return "neg";
    if (grams > 0) return "pos";
    return "";
  }

  var form = document.getElementById("drill-form");
  if (!form) return;

  var picker = document.getElementById("drill-picker");
  var orderBox = document.getElementById("drill-order");
  var list = document.getElementById("drill-list");
  var clearBtn = document.getElementById("drill-clear");
  var submitBtn = document.getElementById("drill-submit");
  var countLabel = document.getElementById("drill-count");
  var resultBox = document.getElementById("drill-result");
  var output = document.getElementById("drill-output");

  var chosen = [];

  function renderOrder() {
    list.textContent = "";
    chosen.forEach(function (file, index) {
      var li = el("li");
      var seq = el("span", "drill-seq", String(index + 1));
      var name = el("span", "drill-file", file.name);
      var size = el(
        "span",
        "muted small",
        (file.size / 1024).toFixed(1) + " KB"
      );
      var controls = el("span", "drill-controls");

      var up = el("button", "btn ghost mini-btn", "上移");
      up.type = "button";
      up.disabled = index === 0;
      up.addEventListener("click", function () {
        if (index === 0) return;
        var tmp = chosen[index - 1];
        chosen[index - 1] = chosen[index];
        chosen[index] = tmp;
        renderOrder();
      });

      var down = el("button", "btn ghost mini-btn", "下移");
      down.type = "button";
      down.disabled = index === chosen.length - 1;
      down.addEventListener("click", function () {
        if (index === chosen.length - 1) return;
        var tmp = chosen[index + 1];
        chosen[index + 1] = chosen[index];
        chosen[index] = tmp;
        renderOrder();
      });

      var remove = el("button", "btn ghost mini-btn danger", "移除");
      remove.type = "button";
      remove.addEventListener("click", function () {
        chosen.splice(index, 1);
        renderOrder();
      });

      controls.appendChild(up);
      controls.appendChild(down);
      controls.appendChild(remove);
      li.appendChild(seq);
      li.appendChild(name);
      li.appendChild(size);
      li.appendChild(controls);
      list.appendChild(li);
    });

    orderBox.hidden = chosen.length === 0;
    submitBtn.disabled = chosen.length === 0;
    countLabel.textContent = chosen.length
      ? "已选 " + chosen.length + " / " + MAX_FILES + " 份"
      : "尚未选择文件";
  }

  picker.addEventListener("change", function () {
    var incoming = Array.prototype.slice.call(picker.files || []);
    var room = MAX_FILES - chosen.length;
    if (incoming.length > room) {
      alert("一次演练最多 " + MAX_FILES + " 份，本次仅追加前 " + Math.max(room, 0) + " 份。");
      incoming = incoming.slice(0, room);
    }
    incoming.forEach(function (file) {
      chosen.push(file);
    });
    picker.value = "";
    renderOrder();
  });

  clearBtn.addEventListener("click", function () {
    chosen = [];
    renderOrder();
  });

  function renderInlineError(message) {
    resultBox.hidden = false;
    resultBox.className = "result bad";
    resultBox.textContent = "";
    resultBox.appendChild(el("h3", null, message));
  }

  function renderBatches(data) {
    var box = document.getElementById("drill-batches");
    box.textContent = "";
    data.results.forEach(function (item) {
      var card = el("article", "drill-batch " + item.status);
      var head = el("div", "drill-batch-head");
      head.appendChild(el("span", "drill-seq", String(item.index)));
      head.appendChild(el("span", "drill-file", item.filename));
      var tagText =
        item.status === "accepted"
          ? "试入成功"
          : "整批退回";
      head.appendChild(el("span", "drill-tag " + item.status, tagText));
      card.appendChild(head);

      if (item.status === "accepted") {
        var s = item.summary || {};
        card.appendChild(
          el(
            "p",
            "drill-counts",
            "共 " + s.rows + " 行：新增 " + s.new +
              "，更正 " + s.corrected + "，沿用 " + s.noop + "。"
          )
        );
      } else {
        card.appendChild(el("p", "drill-msg", item.error || "批次未通过校验"));
        var details = item.details || [];
        if (details.length) {
          var ul = el("ul", "drill-details");
          details.forEach(function (detail) {
            var text = "第 " + detail.line + " 行";
            if (detail.ticket_no) text += "（" + detail.ticket_no + "）";
            text += "：" + detail.message;
            ul.appendChild(el("li", null, text));
          });
          card.appendChild(ul);
        }
        if (item.details_truncated) {
          card.appendChild(
            el(
              "p",
              "muted small",
              "仅显示前 " + details.length + " 条，共 " + item.detail_count + " 条。"
            )
          );
        }
        card.appendChild(
          el("p", "muted small", "本批试算改动已全部撤回，后续批次按上一批成功后的状态继续。")
        );
      }
      box.appendChild(card);
    });
  }

  function renderTable(data) {
    var table = document.getElementById("drill-table");
    var tbody = table.querySelector("tbody");
    var tfoot = table.querySelector("tfoot");
    tbody.textContent = "";
    tfoot.textContent = "";

    var baseline = {};
    (data.baseline_table.rows || []).forEach(function (row) {
      baseline[row.street] = row;
    });

    data.final_table.rows.forEach(function (row) {
      var tr = el("tr");
      tr.appendChild(el("th", null, row.street));
      tr.appendChild(el("td", "num", formatKg(row.current_grams)));
      var adj = el("td", "num " + signClass(row.adjustment_grams), formatKg(row.adjustment_grams));
      tr.appendChild(adj);
      tr.appendChild(el("td", "num strong", formatKg(row.total_grams)));
      var base = baseline[row.street];
      tr.appendChild(
        el("td", "num muted", base ? formatKg(base.total_grams) : "0")
      );
      tbody.appendChild(tr);
    });

    var totals = data.final_table.totals;
    var baseTotals = data.baseline_table.totals;
    var footTr = el("tr");
    footTr.appendChild(el("th", null, "合计"));
    footTr.appendChild(el("td", "num", formatKg(totals.current_grams)));
    footTr.appendChild(el("td", "num", formatKg(totals.adjustment_grams)));
    footTr.appendChild(el("td", "num strong", formatKg(totals.total_grams)));
    footTr.appendChild(el("td", "num muted", formatKg(baseTotals.total_grams)));
    tfoot.appendChild(footTr);
  }

  function renderResult(data) {
    resultBox.hidden = true;
    output.hidden = false;
    document.getElementById("drill-month-label").textContent = data.pending_month;
    document.getElementById("drill-meta").textContent =
      "共 " + data.batch_count + " 批：试入成功 " + data.accepted_count +
      " 批，退回 " + data.rejected_count +
      " 批；全部按起始待封月 " + data.pending_month + " 核算。";
    document.getElementById("drill-baseline-note").textContent =
      "「正式账合计」列为演练开始时待封月 " + data.pending_month +
      " 的底表快照，供与试算结果对照；演练期间正式账的任何变化都不会改变本次核算。";
    renderBatches(data);
    renderTable(data);
    output.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    if (!chosen.length) {
      renderInlineError("请至少选择一份 CSV 再开始演练");
      return;
    }

    var body = new FormData();
    // Appending in array order preserves the clerk's chosen order.
    chosen.forEach(function (file) {
      body.append("files", file, file.name);
    });

    submitBtn.disabled = true;
    submitBtn.textContent = "逐批试算中…";

    fetch("/api/drill", {
      method: "POST",
      body: body,
      headers: { "X-CSRF-Token": csrfToken(), "Accept": "application/json" },
    })
      .then(function (response) {
        return response.json().then(function (data) {
          if (!response.ok) data.ok = false;
          return data;
        });
      })
      .catch(function () {
        return { ok: false, error: "网络中断，演练未完成，请重试（演练不会改动正式账）" };
      })
      .then(function (data) {
        submitBtn.disabled = false;
        submitBtn.textContent = "开始逐批试入";
        if (data.ok) {
          renderResult(data);
        } else {
          renderInlineError(data.error || "演练未能完成");
        }
      });
  });
})();
