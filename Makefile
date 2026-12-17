PREFIX ?= $(HOME)/.local
RULE   = 70-rexus-arka-ii.rules

.PHONY: help check test run install uninstall udev-install udev-uninstall

help:
	@echo "make check          byte-compile the sources"
	@echo "make test           run unit tests"
	@echo "make run            start the GUI from this directory"
	@echo "make install        install to $(PREFIX) (arka-ctl, arka-gui, launcher)"
	@echo "make uninstall      remove the above"
	@echo "make udev-install   install udev rule (needs sudo)"

check:
	python3 -m py_compile arka_ctl.py arka_gui.py

test:
	python3 -m unittest test_arka_ctl.py -v

run:
	python3 arka_gui.py

install: check
	install -d $(PREFIX)/share/rexus-arka-ii $(PREFIX)/bin $(PREFIX)/share/applications
	install -m 0644 arka_ctl.py arka_gui.py $(RULE) $(PREFIX)/share/rexus-arka-ii/
	printf '#!/bin/sh\nexec python3 $(PREFIX)/share/rexus-arka-ii/arka_ctl.py "$$@"\n' > $(PREFIX)/bin/arka-ctl
	printf '#!/bin/sh\nexec python3 $(PREFIX)/share/rexus-arka-ii/arka_gui.py "$$@"\n' > $(PREFIX)/bin/arka-gui
	chmod 0755 $(PREFIX)/bin/arka-ctl $(PREFIX)/bin/arka-gui
	install -m 0644 rexus-arka-ii.desktop $(PREFIX)/share/applications/

uninstall:
	rm -rf $(PREFIX)/share/rexus-arka-ii
	rm -f $(PREFIX)/bin/arka-ctl $(PREFIX)/bin/arka-gui $(PREFIX)/share/applications/rexus-arka-ii.desktop

udev-install:
	sudo install -m 0644 $(RULE) /etc/udev/rules.d/$(RULE)
	sudo udevadm control --reload-rules
	sudo udevadm trigger --subsystem-match=hidraw

udev-uninstall:
	sudo rm -f /etc/udev/rules.d/$(RULE)
	sudo udevadm control --reload-rules
