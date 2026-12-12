// Copyright (c) 2026, Solede SA and contributors
// For license information, please see license.txt

// Il modulo è quello comune dei collegamenti alle banche: qui solo la configurazione.
frappe.ui.form.on("Qonto Connection", {
	refresh(frm) {
		frappe.require("/assets/solede_openbanking/js/collegamento_bancario.js", () =>
			solede_openbanking.collegamento_bancario(frm, {
				banca: "Qonto",
				api: "solede_openbanking.api.qonto",
				sync: "solede_openbanking.qonto_sync",
				rinnova: "solede_openbanking.qonto_sync.rinnova",
			})
		);
	},
});
