function getCookie(name) {
	let cookieValue = null;
	if (document.cookie && document.cookie !== "") {
		const cookies = document.cookie.split(";");
		for (let i = 0; i < cookies.length; i++) {
			const cookie = cookies[i].trim();
			// Does this cookie string begin with the name we want?
			if (cookie.substring(0, name.length + 1) === name + "=") {
				cookieValue = decodeURIComponent(cookie.substring(name.length + 1));
				break;
			}
		}
	}
	return cookieValue;
}

function getAssetImportTemplate() {
	// Use SweetAlert for the confirmation dialog
	Swal.fire({
		text: i18nMessages.downloadTemplate,
		icon: "question",
		showCancelButton: true,
		confirmButtonColor: "#008000",
		cancelButtonColor: "#6c757d",
		confirmButtonText: i18nMessages.confirm,
		cancelButtonText: i18nMessages.cancel,
	}).then(function (result) {
		if (result.isConfirmed) {
			$.ajax({
				type: "GET",
				url: "/asset/asset-excel",
				dataType: "binary",
				xhrFields: {
					responseType: "blob",
				},
				success: function (response) {
					const file = new Blob([response], {
						type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
					});
					const url = URL.createObjectURL(file);
					const link = document.createElement("a");
					link.href = url;
					link.download = "asset_excel.xlsx";
					document.body.appendChild(link);
					link.click();
				},
				error: function (xhr, textStatus, errorThrown) {
					console.error("Error downloading file:", errorThrown);
				},
			});
		}
	});

}

$(document).ready(function () {
	$("#import-dropdown").hide();
	// asset category accordion
	$(".oh-accordion-meta__header--custom").on("click", function () {
		$(this).toggleClass("oh-accordion-meta__header--show");
		$(this).next().toggleClass("d-none");
	});

	function updateAssetCount(assetCategoryId) {
		// used to update the count of asset in asset category
		var csrf_token = $('input[name="csrfmiddlewaretoken"]').attr("value");
		$.ajax({
			type: "POST",
			url: "/asset/asset-count-update/",
			data: {
				asset_category_id: assetCategoryId,
				csrfmiddlewaretoken: csrf_token,
			},
			dataType: "json",
			success: function (response) {
				$(`#asset-count${assetCategoryId}`).text(response);
			},
		});
	}

	// when created the count of the asset category
	$(".asset-create").on("click", function () {
		var assetCategoryId = $(this).attr("data-category-id").trim();
		setTimeout(function () {
			updateAssetCount(assetCategoryId);
		}, 1000);
	});

	//  search dropdown hiding

	// Hide the select element initially
	$("select[name='type']").hide();

	// Listen for changes to the search input field
	$("input[name='search']").on("input", function () {
		// If the input value is not empty, show the select element
		if ($(this).val().trim() !== "") {
			$("select[name='type']").show();
		} else {
			$("select[name='type']").hide();
		}
	});
	$("#import-button").on("click", function () {
		$("#import-dropdown").show();
	});
	$(".close-import").on("click", function () {
		$("#import-dropdown").hide();
	});
});


$(".asset-info-import").click(function (e) {
	e.preventDefault();
	getAssetImportTemplate();
});

function escapeAssetHtml(str) {
	return String(str || "")
		.replace(/&/g, "&amp;")
		.replace(/</g, "&lt;")
		.replace(/>/g, "&gt;")
		.replace(/"/g, "&quot;")
		.replace(/'/g, "&#39;");
}

function reloadAssetViewsAfterDelete(selectedKey) {
	if (typeof clearSelection === "function") {
		clearSelection(selectedKey || "selectedInstances");
	} else {
		$("#" + (selectedKey || "selectedInstances")).attr("data-ids", "[]");
	}
	$(".list-table-row, .bulk-list-table-row").prop("checked", false);
	$(".highlight-selected").removeClass("highlight-selected");
	$('[id^="unselect_"], [id^="bulk_udate_"], [id^="bulk_delete_"], .hlv-export-trigger').addClass("d-none");
	$('[id^="select_"]').removeClass("d-none");
	$('[id^="count_"]').text("0");
	$('[class*="count_"]').filter(function () {
		return /(?:^|\s)count_/.test(this.className);
	}).text("0");

	$("#genericModal").removeClass("oh-modal--show");
	if ($(".reload-record").length) {
		$(".reload-record").first().click();
	} else if ($("#applyFilter").length) {
		$("#applyFilter").click();
	} else if ($("#filterForm2 .filterButton").length) {
		$("#filterForm2 .filterButton").click();
	} else {
		window.location.reload();
	}
	$("#reloadMessagesButton").click();
}

document.body.addEventListener("assetListRefresh", function () {
	$("#genericModal").removeClass("oh-modal--show");
	if ($(".reload-record").length) {
		$(".reload-record").first().click();
	} else if ($("#applyFilter").length) {
		$("#applyFilter").click();
	}
	$("#reloadMessagesButton").click();
});

document.addEventListener("htmx:confirm", function (e) {
	var elt = e.detail && e.detail.elt;
	if (!elt || !elt.classList || !elt.classList.contains("js-asset-delete-form")) {
		return;
	}
	if (typeof Swal === "undefined") {
		return;
	}
	e.preventDefault();
	var isInUse = elt.getAttribute("data-in-use") === "true";
	var hasAllocations = elt.getAttribute("data-has-allocations") === "true";
	var msg = elt.getAttribute("data-confirm-message") || e.detail.question;
	Swal.fire({
		title: isInUse
			? "Warning: Asset Currently In Use!"
			: hasAllocations
				? "Warning: Asset Has Allocation History"
				: "Delete Asset?",
		text: msg,
		icon: isInUse || hasAllocations ? "warning" : "question",
		showCancelButton: true,
		confirmButtonColor: "#d33",
		cancelButtonColor: "#6c757d",
		confirmButtonText: isInUse || hasAllocations ? "Yes, Delete Asset" : "Delete",
		cancelButtonText: "Cancel",
	}).then(function (result) {
		if (result.isConfirmed) {
			e.detail.issueRequest(true);
		}
	});
});

$(document).on("click", "#bulkDeleteAssets, .js-bulk-delete-assets", function (e) {
	e.preventDefault();
	e.stopPropagation();

	var $trigger = $(this);
	var selectedKey = $trigger.attr("data-selected-key") || "selectedInstances";
	var deleteUrl = $trigger.attr("data-delete-url") || "/asset/asset-bulk-delete/";
	var rawIds = $("#" + selectedKey).attr("data-ids") || "[]";
	var ids = [];
	try {
		ids = JSON.parse(rawIds);
	} catch (err) {
		ids = [];
	}

	if (!ids.length) {
		Swal.fire({
			text: (typeof i18nMessages !== "undefined" && i18nMessages.noRowsSelected) || "No rows are selected.",
			icon: "warning",
			confirmButtonText: (typeof i18nMessages !== "undefined" && i18nMessages.close) || "Close",
		});
		return;
	}

	$.ajax({
		type: "POST",
		url: deleteUrl,
		data: {
			csrfmiddlewaretoken: getCookie("csrftoken"),
			ids: JSON.stringify(ids),
			preview: "1",
		},
		success: function (preview) {
			var inUseCount = preview.in_use_count || 0;
			var allocatedOnlyCount = preview.allocated_only_count || 0;
			var hasWarning = inUseCount > 0 || allocatedOnlyCount > 0;
			var title = hasWarning
				? "Warning: Selected Assets Include In-Use Items!"
				: "Bulk Delete Assets";

			var htmlParts = [];
			if (inUseCount > 0) {
				htmlParts.push(
					'<div style="text-align:left;background:#fef2f2;border:1px solid #fecaca;border-radius:8px;padding:10px 12px;margin-bottom:10px;color:#991b1b;font-size:13px;">' +
						"<strong>" + inUseCount + " selected asset(s) are currently IN USE:</strong>" +
						'<ul style="margin:6px 0 0 18px;padding:0;max-height:150px;overflow-y:auto;">'
				);
				var items = preview.in_use_assets || [];
				var shown = items.slice(0, 8);
				shown.forEach(function (item) {
					var assignees = (item.assignees || []).join(", ");
					htmlParts.push(
						"<li><strong>" +
							escapeAssetHtml(item.tracking_id) +
							"</strong> — " +
							escapeAssetHtml(item.name) +
							(assignees ? " <em>(Assigned to: " + escapeAssetHtml(assignees) + ")</em>" : "") +
							"</li>"
					);
				});
				if (items.length > shown.length) {
					htmlParts.push("<li><em>...and " + (items.length - shown.length) + " more</em></li>");
				}
				htmlParts.push("</ul></div>");
			}
			if (allocatedOnlyCount > 0) {
				htmlParts.push(
					'<p style="color:#92400e;font-size:13px;margin:0 0 8px;">' +
						allocatedOnlyCount +
						" selected asset(s) also have past allocation records." +
						"</p>"
				);
			}
			if (hasWarning) {
				htmlParts.push(
					'<p style="color:#4b5563;font-size:13px;margin:0;">Deleting all <strong>' +
						ids.length +
						"</strong> selected asset(s) will permanently remove them and clear their allocation history. Proceed?</p>"
				);
			} else {
				htmlParts.push(
					'<p style="color:#4b5563;font-size:13px;margin:0;">Do you want to permanently delete the <strong>' +
						ids.length +
						"</strong> selected asset(s)?</p>"
				);
			}

			Swal.fire({
				title: title,
				html: htmlParts.join(""),
				icon: hasWarning ? "warning" : "error",
				showCancelButton: true,
				confirmButtonColor: "#d33",
				cancelButtonColor: "#6c757d",
				confirmButtonText: hasWarning ? "Yes, Delete All Selected" : "Delete",
				cancelButtonText: (typeof i18nMessages !== "undefined" && i18nMessages.cancel) || "Cancel",
			}).then(function (result) {
				if (!result.isConfirmed) return;
				if (typeof hlvBulkDeleteProgress === "function") {
					hlvBulkDeleteProgress(ids.length, "Deleting assets");
				}
				$.ajax({
					type: "POST",
					url: deleteUrl,
					data: {
						csrfmiddlewaretoken: getCookie("csrftoken"),
						ids: JSON.stringify(ids),
						confirm_in_use: "true",
					},
					error: function () {
						Swal.close();
						Swal.fire({
							text: "Could not delete the selected assets.",
							icon: "error",
						});
					},
					success: function (response) {
						reloadAssetViewsAfterDelete(selectedKey);
						if (typeof hlvShowBulkDeleteSummary === "function") {
							hlvShowBulkDeleteSummary(response);
						} else {
							Swal.fire({
								title: "Bulk Delete Complete",
								text: (response.deleted || 0) + " deleted, " + (response.failed || 0) + " failed.",
								icon: response.failed ? "warning" : "success",
							});
						}
					},
				});
			});
		},
		error: function () {
			Swal.fire({
				text: "Failed to inspect selected assets before deletion.",
				icon: "error",
			});
		},
	});
});
