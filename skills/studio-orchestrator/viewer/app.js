/* 零依赖本地被动审阅面板前端逻辑：所有动态文本一律使用 textContent 纯文本渲染，严禁拼接 HTML 字符串 */
"use strict";

(function () {
  const ROLE_LABELS = {
    hero_subject: "主体参考图",
    style_ref: "风格参考图",
    brand_overlay: "品牌徽标/贴片",
    reference: "通用参考资料",
  };

  const STATUS_LABELS = {
    plan_draft: "方案草稿",
    pending: "待生成",
    generated: "已生成",
    awaiting_human: "待人工审阅",
    critic_passed: "质检通过",
    critic_retry: "自动重试中",
    needs_human: "需人工把关",
    locked: "已锁定",
    rework: "待返工",
    stale: "已过期",
    in_progress: "进行中",
    awaiting_review: "待审核",
    approved: "已批准",
    completed: "已完成",
  };

  const QUICK_TAGS = ["太暗", "主体变形", "构图不对", "风格不符"];
  const ALLOWED_UPLOAD_TYPES = new Set([
    "image/png",
    "image/jpeg",
    "image/webp",
    "text/plain",
    "text/markdown",
    "application/pdf",
    "application/json",
  ]);
  const MAX_REQUEST_BYTES = 20 * 1024 * 1024;

  const appState = {
    data: null,
    selectedStageId: null,
    lastFooterStageId: null,
    draftDecisions: {},
    selectedFile: null,
  };

  function resetCopyPanel() {
    const copyPanel = document.getElementById("copy-panel");
    const copyInput = document.getElementById("copy-instruction-input");
    const copyStatus = document.getElementById("copy-status");
    if (copyPanel) copyPanel.classList.add("hidden");
    if (copyInput) copyInput.value = "";
    if (copyStatus) copyStatus.textContent = "";
  }

  function updateDecisionChipClasses(chipEntries, selectedValue) {
    chipEntries.forEach(({ chip, opt }) => {
      chip.classList.toggle(opt.cls, opt.value === selectedValue);
    });
  }

  function getStudioToken() {
    const meta = document.querySelector('meta[name="studio-token"]');
    return meta ? meta.getAttribute("content") || "" : "";
  }

  function isSafeFileUrl(url) {
    return typeof url === "string" && url.startsWith("/files/");
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function statusPillClass(status) {
    if (
      status === "approved" ||
      status === "completed" ||
      status === "locked" ||
      status === "critic_passed"
    ) {
      return "pill status-pill-" + status;
    }
    if (status === "stale") {
      return "pill status-pill-stale";
    }
    if (
      status === "rework" ||
      status === "needs_human" ||
      status === "critic_retry"
    ) {
      return "pill status-pill-" + status;
    }
    return "pill status-pill-default";
  }

  function formatStatus(status) {
    return STATUS_LABELS[status] || status || "未知";
  }

  function showError(message) {
    const banner = document.getElementById("error-banner");
    const text = document.getElementById("error-banner-text");
    if (!message) {
      banner.classList.add("hidden");
      text.textContent = "";
      return;
    }
    text.textContent = message;
    banner.classList.remove("hidden");
  }

  function decisionKey(stageId, unitId) {
    return String(stageId || "") + "::" + String(unitId || "");
  }

  function initDecisionForUnit(stageId, unit, widget) {
    const key = decisionKey(stageId, unit.id);
    const currentRev =
      typeof unit.current_revision === "number" ? unit.current_revision : 0;
    const currentStatus = unit.status || "";
    const existing = appState.draftDecisions[key];
    if (
      existing &&
      existing.artifact_revision === currentRev &&
      existing.unit_status === currentStatus
    ) {
      return existing;
    }
    let defaultAction = "keep";
    if (widget === "plan_cards") {
      defaultAction = currentStatus === "plan_draft" ? "approve_plan" : "keep";
    } else if (currentStatus === "stale") {
      defaultAction = "accept_stale";
    } else if (
      currentStatus === "awaiting_human" ||
      currentStatus === "critic_passed" ||
      currentStatus === "needs_human"
    ) {
      defaultAction = "lock";
    }
    const entry = {
      action: defaultAction,
      tags: [],
      comment_plain: "",
      artifact_revision: currentRev,
      unit_status: currentStatus,
    };
    appState.draftDecisions[key] = entry;
    return entry;
  }

  function reconcileDraftDecisions(data) {
    const unitsById = new Map();
    (Array.isArray(data && data.units) ? data.units : []).forEach((u) => {
      if (u && typeof u.id === "string") {
        unitsById.set(u.id, u);
      }
    });
    let invalidated = false;
    Object.keys(appState.draftDecisions).forEach((key) => {
      const sepIdx = key.indexOf("::");
      const unitId = sepIdx >= 0 ? key.slice(sepIdx + 2) : "";
      const unit = unitsById.get(unitId);
      const draft = appState.draftDecisions[key];
      if (!unit || !draft) {
        delete appState.draftDecisions[key];
        invalidated = true;
        return;
      }
      const currentRev =
        typeof unit.current_revision === "number" ? unit.current_revision : 0;
      const currentStatus = unit.status || "";
      if (
        draft.artifact_revision !== currentRev ||
        draft.unit_status !== currentStatus
      ) {
        delete appState.draftDecisions[key];
        invalidated = true;
      }
    });
    return invalidated;
  }

  function getActiveStage() {
    const data = appState.data;
    if (!data || !Array.isArray(data.stages) || data.stages.length === 0) {
      return null;
    }
    if (appState.selectedStageId) {
      const matched = data.stages.find((s) => s.id === appState.selectedStageId);
      if (matched) return matched;
    }
    const cur = data.stages.find((s) => s.id === data.current_stage_id);
    return cur || data.stages[0];
  }

  function renderHeader() {
    const data = appState.data;
    const domain = data.domain || {};
    document.getElementById("domain-badge").textContent =
      domain.display_name || "通用项目";
    document.getElementById("rev-badge").textContent =
      "第 " + String(data.project_revision ?? 0) + " 版";
    document.getElementById("project-title").textContent =
      data.project_name || "未命名项目";
    document.getElementById("project-brief").textContent =
      data.user_brief_plain || "";

    const banner = document.getElementById("intake-banner");
    const bannerText = document.getElementById("intake-banner-text");
    const pending = Array.isArray(data.pending_intake_items)
      ? data.pending_intake_items
      : [];
    if (pending.length > 0) {
      bannerText.textContent =
        "共有 " +
        String(pending.length) +
        " 份新上传的参考素材暂存于待处理区，请先回到聊天窗口让助手完成读取与影响评估后再继续推进。";
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
      bannerText.textContent = "";
    }
  }

  function renderStageBar(activeStage) {
    const bar = document.getElementById("stage-bar");
    bar.replaceChildren();
    const stages = appState.data.stages || [];
    stages.forEach((stage, idx) => {
      const btn = el(
        "button",
        "stage-step" + (activeStage && stage.id === activeStage.id ? " active" : "")
      );
      btn.type = "button";
      const top = el("div", "stage-step-top");
      top.appendChild(el("span", "", "阶段 " + String(idx + 1)));
      top.appendChild(
        el("span", statusPillClass(stage.status), formatStatus(stage.status))
      );
      btn.appendChild(top);
      btn.appendChild(
        el("div", "stage-step-title", stage.title_plain || stage.id)
      );
      btn.addEventListener("click", () => {
        if (appState.selectedStageId !== stage.id) {
          appState.selectedStageId = stage.id;
          resetCopyPanel();
          renderAll();
        }
      });
      bar.appendChild(btn);
    });
  }

  function buildProDetails(title, obj) {
    const details = el("details", "pro-details");
    const summary = el("summary", "", title || "专业详情");
    details.appendChild(summary);
    const pre = el("pre", "pro-pre", JSON.stringify(obj, null, 2));
    details.appendChild(pre);
    return details;
  }

  function buildReferenceCard(item, badgeText) {
    const card = el("div", "ref-card");
    if (
      typeof item.media_type === "string" &&
      item.media_type.startsWith("image/") &&
      isSafeFileUrl(item.url)
    ) {
      const img = el("img", "ref-thumb");
      img.src = item.url;
      img.alt = item.user_note || item.id || "参考图";
      card.appendChild(img);
    } else {
      const box = el("div", "file-placeholder");
      box.appendChild(el("div", "", item.media_type || "文件"));
      if (isSafeFileUrl(item.url)) {
        const link = el("a", "download-link", "查看/下载文件");
        link.href = item.url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        box.appendChild(link);
      }
      card.appendChild(box);
    }

    const metaRow = el("div", "unit-badges");
    metaRow.appendChild(
      el("span", "pill status-pill-default", ROLE_LABELS[item.role] || item.role || "参考")
    );
    if (badgeText) {
      metaRow.appendChild(el("span", "pill status-pill-stale", badgeText));
    }
    card.appendChild(metaRow);
    card.appendChild(el("div", "", item.user_note || "（无备注说明）"));
    return card;
  }

  function renderIntakeWidget(container) {
    const card = el("section", "section-card");
    card.appendChild(el("h2", "section-title", "上传参考素材"));
    card.appendChild(
      el(
        "p",
        "section-desc",
        "支持图片（PNG/JPG/WEBP）及文本、Markdown、PDF、JSON 文件。上传后会自动进入待处理区，等待助手确认后再参与生成。"
      )
    );

    const layout = el("div", "upload-layout");

    // 左侧拖拽与文件选择表单
    const formCol = el("div", "field-group");
    const dropzone = el("div", "dropzone");
    const dropTitle = el(
      "strong",
      "",
      appState.selectedFile
        ? "已选择：" + appState.selectedFile.name
        : "拖拽文件到此处，或点击选择本地文件"
    );
    const dropHint = el(
      "span",
      "dropzone-hint",
      "单次上传请求不超过 20 MB（建议原文件不超过 14 MB）"
    );
    const fileInput = document.createElement("input");
    fileInput.type = "file";
    fileInput.accept =
      ".png,.jpg,.jpeg,.webp,.txt,.md,.pdf,.json,image/png,image/jpeg,image/webp,text/plain,text/markdown,application/pdf,application/json";
    fileInput.className = "hidden";

    dropzone.appendChild(dropTitle);
    dropzone.appendChild(dropHint);

    // fileInput 置于 dropzone 外部并阻止事件冒泡，杜绝 click() 递归触发栈溢出
    fileInput.addEventListener("click", (e) => {
      e.stopPropagation();
    });
    dropzone.addEventListener("click", (e) => {
      if (e.target !== fileInput) {
        fileInput.click();
      }
    });
    dropzone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.classList.add("dragover");
    });
    dropzone.addEventListener("dragleave", () => {
      dropzone.classList.remove("dragover");
    });
    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");
      const files = e.dataTransfer ? e.dataTransfer.files : null;
      if (files && files.length > 0) {
        appState.selectedFile = files[0];
        dropTitle.textContent = "已选择：" + files[0].name;
      }
    });
    fileInput.addEventListener("change", () => {
      if (fileInput.files && fileInput.files.length > 0) {
        appState.selectedFile = fileInput.files[0];
        dropTitle.textContent = "已选择：" + fileInput.files[0].name;
      }
    });

    const roleLabel = el("label", "field-label", "素材角色");
    const roleSelect = el("select", "select-input");
    Object.keys(ROLE_LABELS).forEach((key) => {
      const opt = el("option", "", ROLE_LABELS[key]);
      opt.value = key;
      roleSelect.appendChild(opt);
    });

    const noteLabel = el("label", "field-label", "用大白话描述这份素材的作用");
    const noteInput = el("textarea", "text-input");
    noteInput.rows = 3;
    noteInput.placeholder = "例如：这是产品正面实拍，请严格保持外观和Logo位置不变";

    const uploadBtn = el("button", "btn btn-primary", "上传并加入待处理清单");
    uploadBtn.type = "button";
    const uploadStatus = el("div", "upload-status", "");

    uploadBtn.addEventListener("click", async () => {
      showError("");
      const file = appState.selectedFile;
      if (!file) {
        uploadStatus.textContent = "请先选择一个本地文件。";
        return;
      }
      const guessedType = inferMediaType(file);
      if (!ALLOWED_UPLOAD_TYPES.has(guessedType)) {
        uploadStatus.textContent = "暂不支持该文件类型：" + guessedType;
        return;
      }
      uploadBtn.disabled = true;
      uploadStatus.textContent = "正在读取并安全上传...";
      try {
        const b64 = await readFileAsBase64(file);
        const bodyStr = JSON.stringify({
          filename: file.name,
          media_type: guessedType,
          role: roleSelect.value,
          user_note: noteInput.value || "",
          content_base64: b64,
        });
        if (new Blob([bodyStr]).size > MAX_REQUEST_BYTES) {
          throw new Error("编码后请求体超过 20 MB 上限，请压缩或选用更小的文件。");
        }
        const resp = await fetch("/api/upload", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Studio-Token": getStudioToken(),
          },
          body: bodyStr,
        });
        const result = await resp.json();
        if (!resp.ok) {
          throw new Error(result.error || "上传失败");
        }
        appState.selectedFile = null;
        noteInput.value = "";
        uploadStatus.textContent = "上传成功：" + (result.id || "");
        await loadState();
      } catch (err) {
        uploadStatus.textContent = "上传失败：" + err.message;
      } finally {
        uploadBtn.disabled = false;
      }
    });

    formCol.appendChild(dropzone);
    formCol.appendChild(fileInput);
    formCol.appendChild(roleLabel);
    formCol.appendChild(roleSelect);
    formCol.appendChild(noteLabel);
    formCol.appendChild(noteInput);
    formCol.appendChild(uploadBtn);
    formCol.appendChild(uploadStatus);

    // 右侧已有与待处理素材画廊
    const galleryCol = el("div", "field-group");
    galleryCol.appendChild(el("strong", "", "已上传参考素材"));
    const grid = el("div", "ref-grid");
    const refs = appState.data.reference_assets || [];
    const pending = appState.data.pending_intake_items || [];
    refs.forEach((item) => grid.appendChild(buildReferenceCard(item, "")));
    pending.forEach((item) =>
      grid.appendChild(buildReferenceCard(item, "待处理"))
    );
    if (refs.length === 0 && pending.length === 0) {
      galleryCol.appendChild(
        el("div", "empty-state", "暂时还没有上传参考素材。")
      );
    } else {
      galleryCol.appendChild(grid);
    }

    layout.appendChild(formCol);
    layout.appendChild(galleryCol);
    card.appendChild(layout);
    container.appendChild(card);
  }

  function inferMediaType(file) {
    if (file.type && ALLOWED_UPLOAD_TYPES.has(file.type.toLowerCase())) {
      return file.type.toLowerCase();
    }
    const name = (file.name || "").toLowerCase();
    if (name.endsWith(".png")) return "image/png";
    if (name.endsWith(".jpg") || name.endsWith(".jpeg")) return "image/jpeg";
    if (name.endsWith(".webp")) return "image/webp";
    if (name.endsWith(".md")) return "text/markdown";
    if (name.endsWith(".txt")) return "text/plain";
    if (name.endsWith(".pdf")) return "application/pdf";
    if (name.endsWith(".json")) return "application/json";
    return file.type || "application/octet-stream";
  }

  function readFileAsBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const str = String(reader.result || "");
        const commaIdx = str.indexOf(",");
        resolve(commaIdx >= 0 ? str.slice(commaIdx + 1) : str);
      };
      reader.onerror = () => reject(new Error("读取本地文件失败"));
      reader.readAsDataURL(file);
    });
  }

  function renderPlanCardsWidget(container, activeStage) {
    const data = appState.data;
    const units = data.units || [];
    const groups = Array.isArray(data.groups) ? data.groups : [];
    const domain = data.domain || {};
    const unitLabel = domain.unit_label || "单元";
    const stageId = activeStage ? activeStage.id : "plan";

    const section = el("section", "section-card");
    section.appendChild(el("h2", "section-title", "方案与规划确认"));
    section.appendChild(
      el(
        "p",
        "section-desc",
        "请逐项确认每个" +
          unitLabel +
          "的白话规划；如需调整，请直接勾选“需要调整”并写下想法。"
      )
    );

    if (units.length === 0) {
      section.appendChild(
        el("div", "empty-state", "当前还没有待确认的规划卡片。")
      );
      container.appendChild(section);
      return;
    }

    const grouped = new Map();
    groups.forEach((grp) => grouped.set(grp.id, { group: grp, units: [] }));
    const ungrouped = [];
    units.forEach((unit) => {
      if (unit.group_id && grouped.has(unit.group_id)) {
        grouped.get(unit.group_id).units.push(unit);
      } else {
        ungrouped.push(unit);
      }
    });

    const buckets = Array.from(grouped.values()).filter(
      (b) => b.units.length > 0
    );
    if (ungrouped.length > 0) {
      buckets.push({
        group: { id: "_other", title_plain: "其他" + unitLabel, summary_plain: "" },
        units: ungrouped,
      });
    }

    buckets.forEach(({ group, units: groupUnits }) => {
      const block = el("div", "group-block");
      const header = el("div", "group-header");
      header.appendChild(
        el("h3", "group-title", group.title_plain || group.id)
      );
      if (group.summary_plain) {
        header.appendChild(el("p", "group-summary", group.summary_plain));
      }
      block.appendChild(header);

      const list = el("div", "plan-card-list");
      groupUnits.forEach((unit) => {
        const dec = initDecisionForUnit(stageId, unit, "plan_cards");
        const card = el("article", "unit-card");
        const cardHead = el("div", "unit-card-header");
        cardHead.appendChild(
          el("span", "pill status-pill-default", unit.id || unitLabel)
        );
        cardHead.appendChild(
          el("span", statusPillClass(unit.status), formatStatus(unit.status))
        );
        card.appendChild(cardHead);
        card.appendChild(
          el("p", "unit-summary", unit.summary_plain || "（暂无白话摘要）")
        );

        if (unit.status !== "plan_draft") {
          card.appendChild(
            el(
              "div",
              "dropzone-hint",
              "该项当前非方案草稿状态，提交时将保持不变。"
            )
          );
        } else {
          const row = el("div", "decision-row");
          const chipEntries = [];
          [
            { value: "approve_plan", label: "认可方案", cls: "selected-pass" },
            { value: "rework", label: "需要调整", cls: "selected-rework" },
          ].forEach((opt) => {
            const chip = el(
              "label",
              "radio-chip" + (dec.action === opt.value ? " " + opt.cls : "")
            );
            const radio = document.createElement("input");
            radio.type = "radio";
            radio.name = "plan_" + unit.id;
            radio.value = opt.value;
            radio.checked = dec.action === opt.value;
            radio.addEventListener("change", () => {
              dec.action = opt.value;
              dec.artifact_revision =
                typeof unit.current_revision === "number"
                  ? unit.current_revision
                  : 0;
              dec.unit_status = unit.status || "";
              updateDecisionChipClasses(chipEntries, opt.value);
              syncGateDecisionSuggestion();
            });
            chip.appendChild(radio);
            chip.appendChild(el("span", "", opt.label));
            chipEntries.push({ chip, opt });
            row.appendChild(chip);
          });
          card.appendChild(row);

          const comment = el("textarea", "text-input");
          comment.rows = 2;
          comment.placeholder = "对这一项的修改建议（选填）";
          comment.value = dec.comment_plain;
          comment.addEventListener("input", () => {
            dec.comment_plain = comment.value;
          });
          card.appendChild(comment);
        }

        card.appendChild(
          buildProDetails("专业详情", {
            id: unit.id,
            status: unit.status,
            spec_pro: unit.spec_pro,
            lineage: unit.lineage,
          })
        );
        list.appendChild(card);
      });

      block.appendChild(list);
      section.appendChild(block);
    });

    container.appendChild(section);
  }

  function renderArtifactPreview(container, artifact) {
    if (!artifact || !isSafeFileUrl(artifact.url)) {
      container.appendChild(
        el("div", "file-placeholder", "尚未产生可预览的正式产物")
      );
      return;
    }
    const mt = String(artifact.media_type || "").toLowerCase();
    if (mt.startsWith("image/")) {
      const img = el("img", "media-preview");
      img.src = artifact.url;
      img.alt = artifact.id || "产物预览";
      container.appendChild(img);
      return;
    }
    if (mt.startsWith("video/")) {
      const video = el("video", "media-preview");
      video.src = artifact.url;
      video.controls = true;
      container.appendChild(video);
      return;
    }
    if (mt.startsWith("audio/")) {
      const audio = el("audio", "media-preview");
      audio.src = artifact.url;
      audio.controls = true;
      container.appendChild(audio);
      return;
    }
    if (
      mt.startsWith("text/") ||
      mt === "application/json"
    ) {
      const pre = el("pre", "text-preview", "正在加载文本预览...");
      container.appendChild(pre);
      fetch(artifact.url)
        .then((res) => (res.ok ? res.text() : Promise.reject(new Error("加载失败"))))
        .then((txt) => {
          pre.textContent = txt.slice(0, 8000);
        })
        .catch(() => {
          pre.textContent = "无法预览文本内容，请点击下方链接下载查看。";
        });
      const dl = el("a", "download-link", "下载原始文件（" + (artifact.id || "文件") + "）");
      dl.href = artifact.url;
      dl.target = "_blank";
      dl.rel = "noopener noreferrer";
      container.appendChild(dl);
      return;
    }

    const box = el("div", "file-placeholder");
    box.appendChild(el("div", "", mt || "附件文件"));
    const dl = el("a", "download-link", "打开或下载文件");
    dl.href = artifact.url;
    dl.target = "_blank";
    dl.rel = "noopener noreferrer";
    box.appendChild(dl);
    container.appendChild(box);
  }

  function renderGalleryReviewWidget(container, activeStage) {
    const data = appState.data;
    const refs = data.reference_assets || [];
    const stageUnits = (data.units || []).filter(
      (u) => !activeStage || u.stage_id === activeStage.id
    );

    const layout = el("div", "gallery-layout");

    // 左侧参考素材栏
    const sidebar = el("aside", "ref-sidebar");
    sidebar.appendChild(el("strong", "", "参考素材对照"));
    const sideList = el("div", "ref-sidebar-list");
    if (refs.length === 0) {
      sideList.appendChild(el("div", "dropzone-hint", "暂无已导入参考素材"));
    } else {
      refs.forEach((r) => sideList.appendChild(buildReferenceCard(r, "")));
    }
    sidebar.appendChild(sideList);

    // 右侧联系表网格
    const gridWrap = el("div", "");
    if (stageUnits.length === 0) {
      gridWrap.appendChild(
        el("div", "empty-state", "当前阶段还没有已生成的审阅条目。")
      );
    } else {
      const grid = el("div", "unit-grid");
      stageUnits.forEach((unit) => {
        const dec = initDecisionForUnit(
          activeStage ? activeStage.id : "gallery",
          unit,
          "gallery_review"
        );
        const isStale = unit.status === "stale";
        const card = el("article", "unit-card" + (isStale ? " is-stale" : ""));

        const head = el("div", "unit-card-header");
        head.appendChild(el("strong", "", unit.id || "条目"));
        const badges = el("div", "unit-badges");
        badges.appendChild(
          el("span", "pill status-pill-default", "v" + String(unit.current_revision ?? 0))
        );
        badges.appendChild(
          el("span", statusPillClass(unit.status), formatStatus(unit.status))
        );
        head.appendChild(badges);
        card.appendChild(head);

        card.appendChild(el("p", "unit-summary", unit.summary_plain || ""));

        const primaryArtifact =
          Array.isArray(unit.artifacts) && unit.artifacts.length > 0
            ? unit.artifacts[0]
            : null;
        renderArtifactPreview(card, primaryArtifact);

        // Critic 通俗结论徽章
        const critic =
          unit.lineage && unit.lineage.critic_report
            ? unit.lineage.critic_report
            : null;
        if (critic) {
          const passed = critic.passed === true;
          const summary =
            critic.summary_plain || critic.summary || (passed ? "质检通过" : "需要人工关注");
          card.appendChild(
            el(
              "div",
              "critic-box " + (passed ? "critic-pass" : "critic-fail"),
              (passed ? "质检绿灯：" : "质检红灯：") + summary
            )
          );
        }

        // Stale 过期提醒
        if (isStale) {
          card.appendChild(
            el(
              "div",
              "stale-note",
              "上游参考或设定已变化，此版本已标为过期。你可以选择“打回重做”或“保留旧版”。"
            )
          );
        }

        // 审批选项切换：已锁定默认保持不变，不可审阅状态不自动提交审批动作
        const options = [];
        if (isStale) {
          options.push({ value: "rework", label: "打回重做", cls: "selected-rework" });
          options.push({
            value: "accept_stale",
            label: "保留旧版",
            cls: "selected-stale",
          });
        } else if (unit.status === "locked") {
          options.push({ value: "keep", label: "保持不变（已锁定）", cls: "selected-pass" });
          options.push({ value: "rework", label: "打回重做", cls: "selected-rework" });
        } else if (
          unit.status === "awaiting_human" ||
          unit.status === "critic_passed" ||
          unit.status === "needs_human"
        ) {
          options.push({ value: "lock", label: "锁定通过", cls: "selected-pass" });
          options.push({ value: "rework", label: "打回重做", cls: "selected-rework" });
        } else {
          options.push({ value: "keep", label: "保持不变", cls: "selected-pass" });
        }
        const decRow = el("div", "decision-row");
        const chipEntries = [];
        options.forEach((opt) => {
          const chip = el(
            "label",
            "radio-chip" + (dec.action === opt.value ? " " + opt.cls : "")
          );
          const radio = document.createElement("input");
          radio.type = "radio";
          radio.name = "gal_" + unit.id;
          radio.value = opt.value;
          radio.checked = dec.action === opt.value;
          radio.addEventListener("change", () => {
            dec.action = opt.value;
            dec.artifact_revision =
              typeof unit.current_revision === "number" ? unit.current_revision : 0;
            dec.unit_status = unit.status || "";
            updateDecisionChipClasses(chipEntries, opt.value);
            syncGateDecisionSuggestion();
          });
          chip.appendChild(radio);
          chip.appendChild(el("span", "", opt.label));
          chipEntries.push({ chip, opt });
          decRow.appendChild(chip);
        });
        card.appendChild(decRow);

        if (options.length === 1 && options[0].value === "keep") {
          card.appendChild(
            el(
              "div",
              "dropzone-hint",
              "当前状态暂不可审阅，提交时将保持不变。"
            )
          );
        } else {
          // 快捷问题标签
          const tagRow = el("div", "tag-row");
          QUICK_TAGS.forEach((tag) => {
            const active = dec.tags.includes(tag);
            const tBtn = el("button", "tag-btn" + (active ? " active" : ""), tag);
            tBtn.type = "button";
            tBtn.setAttribute("aria-pressed", String(active));
            tBtn.addEventListener("click", () => {
              const nextActive = !dec.tags.includes(tag);
              if (nextActive) {
                dec.tags = dec.tags.concat([tag]);
              } else {
                dec.tags = dec.tags.filter((t) => t !== tag);
              }
              tBtn.classList.toggle("active", nextActive);
              tBtn.setAttribute("aria-pressed", String(nextActive));
            });
            tagRow.appendChild(tBtn);
          });
          card.appendChild(tagRow);

          const comment = el("textarea", "text-input");
          comment.rows = 2;
          comment.placeholder = "具体修改意见（选填）";
          comment.value = dec.comment_plain;
          comment.addEventListener("input", () => {
            dec.comment_plain = comment.value;
          });
          card.appendChild(comment);
        }

        card.appendChild(
          buildProDetails("专业详情", {
            id: unit.id,
            status: unit.status,
            current_revision: unit.current_revision,
            lineage: unit.lineage,
            spec_pro: unit.spec_pro,
          })
        );
        grid.appendChild(card);
      });
      gridWrap.appendChild(grid);
    }

    layout.appendChild(sidebar);
    layout.appendChild(gridWrap);
    container.appendChild(layout);
  }

  function renderDeliveryWidget(container, activeStage) {
    const data = appState.data;
    const deliverables = Array.isArray(data.deliverables) ? data.deliverables : [];
    const stageId = activeStage ? activeStage.id : "delivery";
    const section = el("section", "section-card");
    section.appendChild(el("h2", "section-title", "最终交付产物"));
    section.appendChild(
      el(
        "p",
        "section-desc",
        "下方仅列出已正式登记的交付文件；如需针对某个条目返工，可在卡片底部选择定向返工。"
      )
    );

    if (deliverables.length === 0) {
      section.appendChild(
        el("div", "empty-state", "当前尚无已登记的最终交付产物。")
      );
    } else {
      const list = el("div", "deliverable-list");
      deliverables.forEach((item) => {
        const card = el("div", "deliverable-card");
        card.appendChild(
          el("strong", "", item.title_plain || item.id || "交付文件")
        );
        renderArtifactPreview(card, item);
        if (isSafeFileUrl(item.url)) {
          const link = el("a", "download-link", "下载交付文件");
          link.href = item.url;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          card.appendChild(link);
        }
        if (item.unit_id) {
          const dKey = decisionKey(stageId, item.unit_id);
          const reworkBadge = el("span", "pill status-pill-rework", "已标记定向返工");
          const rwBtn = el("button", "btn btn-secondary", "");
          rwBtn.type = "button";

          const syncReworkUi = () => {
            const existing = appState.draftDecisions[dKey];
            const queued = Boolean(existing && existing.action === "rework");
            reworkBadge.classList.toggle("hidden", !queued);
            rwBtn.textContent = queued ? "取消对该项定向返工" : "申请对该项定向返工";
            rwBtn.classList.toggle("btn-rework-active", queued);
            rwBtn.classList.toggle("btn-secondary", !queued);
            rwBtn.setAttribute("aria-pressed", String(queued));
          };

          rwBtn.addEventListener("click", () => {
            const existing = appState.draftDecisions[dKey];
            if (existing && existing.action === "rework") {
              delete appState.draftDecisions[dKey];
              syncReworkUi();
              syncGateDecisionSuggestion();
              return;
            }
            const targetUnit = (data.units || []).find(
              (u) => u.id === item.unit_id
            );
            const rev =
              targetUnit && typeof targetUnit.current_revision === "number"
                ? targetUnit.current_revision
                : 0;
            appState.draftDecisions[dKey] = {
              action: "rework",
              tags: [],
              comment_plain: "从交付页发起定向返工",
              artifact_revision: rev,
              unit_status: targetUnit ? targetUnit.status || "" : "",
            };
            syncReworkUi();
            syncGateDecisionSuggestion();
            document.getElementById("global-comment").focus();
          });

          syncReworkUi();
          card.appendChild(reworkBadge);
          card.appendChild(rwBtn);
        }
        list.appendChild(card);
      });
      section.appendChild(list);
    }

    container.appendChild(section);
  }

  function syncGateDecisionSuggestion() {
    const select = document.getElementById("gate-decision-select");
    const activeStage = getActiveStage();
    if (!activeStage) return;
    const decisions = collectCurrentStageDecisions(activeStage);
    const hasRework = Object.values(decisions).some(
      (d) => d.action === "rework" || d.action === "revise_plan"
    );
    select.value = hasRework ? "rework_requested" : "approved";
  }

  function collectCurrentStageDecisions(activeStage) {
    const result = {};
    const widget = activeStage.ui_widget;
    const stageId = activeStage.id;
    const units = appState.data.units || [];
    units.forEach((unit) => {
      if (widget === "gallery_review" && unit.stage_id !== stageId) {
        return;
      }
      const entry = appState.draftDecisions[decisionKey(stageId, unit.id)];
      if (entry && entry.action !== "keep") {
        result[unit.id] = entry;
      }
    });
    return result;
  }

  function renderFooter(activeStage) {
    const footer = document.getElementById("review-footer");
    if (!activeStage || !activeStage.gate || !activeStage.gate.id) {
      footer.classList.add("hidden");
      appState.lastFooterStageId = activeStage ? activeStage.id : null;
      return;
    }
    footer.classList.remove("hidden");
    // 切换阶段或首次进入带门禁阶段时同步默认结论建议，避免残留上一阶段下拉状态
    if (appState.lastFooterStageId !== activeStage.id) {
      syncGateDecisionSuggestion();
      appState.lastFooterStageId = activeStage.id;
    }
  }

  function renderAll() {
    if (!appState.data) return;
    renderHeader();
    const activeStage = getActiveStage();
    renderStageBar(activeStage);

    const main = document.getElementById("main-content");
    main.replaceChildren();
    if (activeStage) {
      if (activeStage.ui_widget === "intake_upload") {
        renderIntakeWidget(main);
      } else if (activeStage.ui_widget === "plan_cards") {
        renderPlanCardsWidget(main, activeStage);
      } else if (activeStage.ui_widget === "gallery_review") {
        renderGalleryReviewWidget(main, activeStage);
      } else if (activeStage.ui_widget === "delivery_view") {
        renderDeliveryWidget(main, activeStage);
      } else {
        main.appendChild(
          el("div", "empty-state", "当前阶段暂无可展示的视图组件。")
        );
      }
    }
    renderFooter(activeStage);
  }

  async function loadState() {
    showError("");
    try {
      const resp = await fetch("/api/state", { cache: "no-store" });
      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(data.error || "加载项目状态失败");
      }
      appState.data = data;
      if (reconcileDraftDecisions(data)) {
        appState.lastFooterStageId = null;
      }
      if (!appState.selectedStageId) {
        appState.selectedStageId = data.current_stage_id || null;
      }
      renderAll();
    } catch (err) {
      showError("无法加载项目状态：" + err.message);
    }
  }

  async function submitReview() {
    showError("");
    const activeStage = getActiveStage();
    if (!activeStage || !activeStage.gate || !activeStage.gate.id) {
      return;
    }

    const submitBtn = document.getElementById("submit-review-btn");
    const copyPanel = document.getElementById("copy-panel");
    const copyInput = document.getElementById("copy-instruction-input");
    const copyStatus = document.getElementById("copy-status");

    submitBtn.disabled = true;
    copyStatus.textContent = "";
    try {
      const unitDecisions = {};
      const collected = collectCurrentStageDecisions(activeStage);
      Object.keys(collected).forEach((uid) => {
        const dec = collected[uid];
        if (dec.action === "keep") {
          return;
        }
        const entry = {
          action: dec.action,
          tags: Array.isArray(dec.tags) ? dec.tags : [],
          comment_plain: dec.comment_plain || "",
        };
        if (
          dec.action !== "approve_plan" &&
          dec.action !== "revise_plan" &&
          activeStage.gate.gate_kind !== "plan_approval"
        ) {
          entry.artifact_revision =
            typeof dec.artifact_revision === "number" ? dec.artifact_revision : 0;
        }
        unitDecisions[uid] = entry;
      });

      const payload = {
        gate_id: activeStage.gate.id,
        base_project_revision: appState.data.project_revision,
        gate_decision: document.getElementById("gate-decision-select").value,
        global_comment_plain: document.getElementById("global-comment").value || "",
        unit_decisions: unitDecisions,
      };

      const resp = await fetch("/api/review", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Studio-Token": getStudioToken(),
        },
        body: JSON.stringify(payload),
      });
      const result = await resp.json();
      if (resp.status === 409) {
        throw new Error(
          (result.error || "项目版本已更新") + "，请点击右上角“刷新最新状态”后再提交。"
        );
      }
      if (!resp.ok) {
        throw new Error(result.error || "提交审核失败");
      }

      copyInput.value = result.copy_instruction || "";
      copyPanel.classList.remove("hidden");
    } catch (err) {
      showError(err.message);
    } finally {
      submitBtn.disabled = false;
    }
  }

  async function copyInstruction() {
    const input = document.getElementById("copy-instruction-input");
    const status = document.getElementById("copy-status");
    const text = input.value || "";
    if (!text) return;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        status.textContent = "已复制";
        return;
      }
    } catch (_err) {
      // 回退至选中文本框复制
    }
    input.select();
    try {
      document.execCommand("copy");
      status.textContent = "已复制";
    } catch (_err) {
      status.textContent = "请按 Ctrl+C 复制";
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    document.getElementById("refresh-btn").addEventListener("click", loadState);
    document
      .getElementById("submit-review-btn")
      .addEventListener("click", submitReview);
    document
      .getElementById("copy-instruction-btn")
      .addEventListener("click", copyInstruction);
    loadState();
  });
})();
