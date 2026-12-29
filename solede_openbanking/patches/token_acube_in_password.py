"""Il token di accesso di A-Cube nelle impostazioni OpenBanking era un campo in chiaro, leggibile da chi apre le
impostazioni e da ogni query sul database. Ora è un campo Password: il valore passa dove Frappe cifra le password
(`solede_common.cifratura.in_password`)."""

from solede_common.cifratura import in_password


def execute():
	in_password("OpenBanking Settings", ("access_token",))
