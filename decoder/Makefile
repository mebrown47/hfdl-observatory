CC ?= gcc
CFLAGS ?= -O3 -Wall -Wextra -std=c11 -D_POSIX_C_SOURCE=200809L -pthread

BASE_CFLAGS := $(shell pkg-config --cflags fftw3f libacars-2 2>/dev/null)
BASE_LIBS   := $(shell pkg-config --libs fftw3f libacars-2 2>/dev/null)
ifeq ($(BASE_LIBS),)
  BASE_CFLAGS := -I/usr/local/include/libacars-2
  BASE_LIBS   := -L/usr/local/lib -lacars-2 -lfftw3f
endif

# Optional Airspy HF+ backend
HAVE_AIRSPYHF := $(shell pkg-config --exists libairspyhf 2>/dev/null && echo 1 || echo 0)
ifeq ($(HAVE_AIRSPYHF),1)
  SDR_CFLAGS += -DHAVE_AIRSPYHF $(shell pkg-config --cflags libairspyhf)
  SDR_LIBS   += $(shell pkg-config --libs libairspyhf)
endif

# Optional SoapySDR backend (SDRplay RSP1A via SoapySDRPlay3, RSP1 via SoapyMiri, RTL-SDR, etc.)
HAVE_SOAPYSDR := $(shell pkg-config --exists SoapySDR 2>/dev/null && echo 1 || echo 0)
ifeq ($(HAVE_SOAPYSDR),1)
  SDR_CFLAGS += -DHAVE_SOAPYSDR $(shell pkg-config --cflags SoapySDR)
  SDR_LIBS   += $(shell pkg-config --libs SoapySDR)
endif

PKG_CFLAGS := $(BASE_CFLAGS) $(SDR_CFLAGS)
LDFLAGS    := $(BASE_LIBS) $(SDR_LIBS) -lm -pthread

SRCS := hfdl_rx.c hfdl_channelizer.c hfdl_demod.c hfdl_proto.c hfdl_sdr.c
OBJS := $(SRCS:.c=.o)
TARGET := hfdl-rx

.PHONY: all clean

all: $(TARGET)

$(TARGET): $(OBJS)
	$(CC) $(CFLAGS) -o $@ $(OBJS) $(LDFLAGS)

%.o: %.c hfdl_tables.h hfdl_channelizer.h hfdl_demod.h hfdl_proto.h hfdl_sdr.h
	$(CC) $(CFLAGS) $(PKG_CFLAGS) -c $< -o $@

clean:
	rm -f $(OBJS) $(TARGET)
