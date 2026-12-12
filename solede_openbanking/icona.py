"""L'icona di solede_openbanking nella schermata delle app: la regola è una sola, in solede_common."""

from solede_common import apps


def visibile():
	return apps.visibile_in_home("solede_openbanking")
