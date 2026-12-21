FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y \
        cups \
        cups-client \
        cups-ipp-utils \
        printer-driver-all \
        avahi-utils \
    && rm -rf /var/lib/apt/lists/*

COPY cupsd.conf /etc/cups/cupsd.conf

RUN mkdir -p /var/run/cups

EXPOSE 631

CMD ["/usr/sbin/cupsd", "-f"]
