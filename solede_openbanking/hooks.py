app_name = "solede_openbanking"
app_title = "Solede Openbanking"
app_publisher = "Solede SA"
app_description = (
	"Integrazione Open Banking per gestire connessioni bancarie, transazioni e pagamenti tramite API PSD2"
)
app_email = "info@solede.com"
app_license = "AGPLv3"

# Apps
# ------------------

required_apps = ["erpnext", "solede_common"]

add_to_apps_screen = [
	{
		"name": app_name,
		"logo": "",
		"title": app_title,
		"route": "/desk/openbanking",
		"has_permission": "solede_openbanking.icona.visibile",
		# posto nella schermata delle app (Desktop Page «Apps»): dopo il contabile (0.3), prima di ERPNext (1)
		"sequence_id": 0.4,
	}
]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/solede_openbanking/css/solede_openbanking.css"
app_include_js = "/assets/solede_openbanking/js/openbanking_helpers.js"

# include js, css files in header of web template
# web_include_css = "/assets/solede_openbanking/css/solede_openbanking.css"
# web_include_js = "/assets/solede_openbanking/js/solede_openbanking.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "solede_openbanking/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
doctype_js = {
	"Bank Transaction": "public/js/bank_transaction.js",
	"Supplier": "public/js/supplier.js",
	"Purchase Invoice": "public/js/purchase_invoice.js",
	"Revolut Connection": "public/js/revolut_connection.js",
	"Qonto Connection": "public/js/qonto_connection.js",
}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "solede_openbanking/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "solede_openbanking.utils.jinja_methods",
# 	"filters": "solede_openbanking.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "solede_openbanking.install.before_install"
# after_install = "solede_openbanking.install.after_install"

# Uninstallation
# ------------

# before_uninstall = "solede_openbanking.uninstall.before_uninstall"
# after_uninstall = "solede_openbanking.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "solede_openbanking.utils.before_app_install"
# after_app_install = "solede_openbanking.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "solede_openbanking.utils.before_app_uninstall"
# after_app_uninstall = "solede_openbanking.utils.after_app_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "solede_openbanking.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# DocType Class
# ---------------
# Override standard doctype classes

# override_doctype_class = {
# 	"ToDo": "custom_app.overrides.CustomToDo"
# }

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }

# Scheduled Tasks
# ---------------

scheduler_events = {
	"hourly": [
		"solede_openbanking.api.scheduled_tasks.sync_all_openbanking_data",
		"solede_openbanking.revolut_sync.sync_revolut_transactions",
	],
	# La chiave d'accesso di Qonto dura un'ora e la sua chiave di rinnovo è monouso: si rinnova solo qui. Movimenti nello
	# stesso lavoro, dopo il rinnovo: un rinnovo brucia la chiave d'accesso che un altro lavoro sta usando
	"cron": {"*/20 * * * *": ["solede_openbanking.qonto_sync.giro"]},
}

doc_events = {"Payment Entry": {"before_save": "solede_openbanking.payment_entry.azzera_data_di_liquidazione_su_rettifica"}}

# Testing
# -------

# before_tests = "solede_openbanking.install.before_tests"

# Overriding Methods
# ------------------------------
#
# Revolut ha registrato il callback OAuth col percorso di solede_riconciliazione e sul certificato non si cambia: il
# vecchio indirizzo risponde col callback di adesso.
override_whitelisted_methods = {"solede_riconciliazione.api.revolut.callback": "solede_openbanking.api.revolut.callback"}
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "solede_openbanking.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["solede_openbanking.utils.before_request"]
# after_request = ["solede_openbanking.utils.after_request"]

# Job Events
# ----------
# before_job = ["solede_openbanking.utils.before_job"]
# after_job = ["solede_openbanking.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"solede_openbanking.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# L'avviso di A-Cube arriva come utente degli avvisi, un Website User: sui siti che chiudono /api agli utenti del
# portale (solede_auth.portal_gate) deve stare nell'elenco. Il metodo accetta solo il ruolo di quell'utente.
portal_api_allowlist = ["/api/method/solede_openbanking.api.webhooks.acube_webhook"]

# Fixtures
# --------
fixtures = [
	# Il ruolo dell'utente con cui A-Cube si presenta ai nostri avvisi (webhook_management.WEBHOOK_ROLE)
	{"dt": "Role", "filters": [["name", "in", ["Avvisi bancari"]]]},
	{
		"dt": "Custom Field",
		"filters": [
			[
				"name",
				"in",
				[
					"Bank Transaction-acube_section",
					"Bank Transaction-acube_transaction_log",
					"Bank Transaction-acube_transaction_id",
					"Bank Transaction-api_source",
					"Bank Transaction-acube_booking_date",
					"Bank Transaction-acube_value_date",
					"Bank Transaction-acube_column_break",
					"Bank Transaction-acube_status",
					"Bank Transaction-acube_category",
					"Bank Transaction-acube_raw_data",
					"Bank Transaction-solede_orig_currency",
					"Bank Transaction-solede_orig_amount",
					"Bank Transaction-solede_beneficiary_iban",
					"Bank Transaction-revolut_completed_at",
					"Bank Transaction-revolut_balance_after",
					"Bank Transaction-revolut_in_sospeso",
					"Bank Account-revolut_account_id",
					"Bank Account-qonto_account_id",
				],
			]
		],
	},
	{
		"dt": "Custom Field",
		"filters": [
			[
				"module",
				"in",
				[
					"Solede Openbanking",
				],
			],
		],
	},
	{
		"dt": "Print Format",
		"filters": [
			[
				"module",
				"in",
				[
					"Solede Openbanking",
				],
			],
		],
	},
	{
		"dt": "Property Setter",
		"filters": [
			[
				"module",
				"in",
				[
					"Solede Openbanking",
				],
			],
		],
	},
	{
		"dt": "Desktop Icon",
		"filters": [["app", "=", "solede_openbanking"]],
	},
]
