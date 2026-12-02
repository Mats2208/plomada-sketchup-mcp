# frozen_string_literal: true

require 'zlib'

module Plomada
  module SU
    # 0.7: change the SketchUp version a .skp says it was saved with, within the 2021+ file family (the same
    # container since 2021: a UTF-16 header and a zip). Rewrites the header stamp, meta/meta.dat's version field,
    # and for a target before 2025 removes the PBR block from every material.xml. Entries that do not change are
    # copied compressed as they are. Versions before 2021 use another format: refused. Mirrors
    # plomada_bridge/skpversion.py.
    module SkpVersion
      BUILDS = { 2021 => '21.0.391', 2022 => '22.0.354', 2023 => '23.0.419', 2024 => '24.0.594',
                 2025 => '25.0.571', 2026 => '26.0.429' }.freeze
      PBR_SINCE = 2025
      MAGIC = "\xFF\xFE\xFF".b

      module_function

      def utf16(str) = MAGIC + [str.length].pack('C') + str.encode('UTF-16LE').b

      def read_utf16(data, pos)
        raise InvalidParams, 'not a SketchUp 2021+ file (no header string)' unless data.byteslice(pos, 3) == MAGIC

        n = data.getbyte(pos + 3)
        [data.byteslice(pos + 4, 2 * n).force_encoding('UTF-16LE').encode('UTF-8'), pos + 4 + (2 * n)]
      end

      def read_version(path)
        head = File.binread(path, 256)
        title, pos = read_utf16(head, 0)
        raise InvalidParams, "not a SketchUp model (#{title})" unless title == 'SketchUp Model'

        read_utf16(head, pos)[0].delete('{}')
      end

      def build_for(year)
        y = year.to_i
        raise InvalidParams, "SketchUp #{y} uses another file format: only SketchUp #{y} itself can write it" if y < 2021
        BUILDS.fetch(y) { raise InvalidParams, "unknown version #{y}; known: #{BUILDS.keys.join(', ')}" }
      end

      def patch_meta(meta, build)
        raise InvalidParams, 'meta.dat without its document tag' unless meta.byteslice(0, 2) == "d\x00".b

        i = meta.index("u\x00".b, 6) or raise InvalidParams, 'meta.dat without a version field'
        n = meta.byteslice(i + 2, 4).unpack1('V')
        out = meta.byteslice(0, i + 2) + [build.bytesize].pack('V') + build.b + meta.byteslice(i + 6 + n..)
        out.byteslice(0, 2) + [out.bytesize - 6].pack('V') + out.byteslice(6..)
      end

      def strip_pbr(xml)
        xml.gsub(%r{\s*<mat:pbrMR\b.*?</mat:pbrMR>}m, '').gsub(%r{\s*<mat:pbrMR\b[^>]*/>}, '')
           .gsub(/\s(?:workflow|pbrPromoState)="[^"]*"/, '')
      end

      # [{name:, method:, crc:, csize:, usize:, time:, date:, attr:, data: compressed bytes}] of the zip in +data+
      # starting at +z0+ (offsets in the zip are relative to it).
      def entries(data, z0)
        eocd = data.rindex("PK\x05\x06".b) or raise InvalidParams, 'no zip end record'
        count, size, off = data.byteslice(eocd + 10, 10).unpack('vVV')
        raise InvalidParams, 'zip central directory out of range' if off + size > data.bytesize

        cd = z0 + off
        cd = off if data.byteslice(cd, 4) != "PK\x01\x02".b # offsets may be absolute
        base = cd - off
        out = []
        p = cd
        count.times do
          raise InvalidParams, 'broken zip central directory' unless data.byteslice(p, 4) == "PK\x01\x02".b

          _, _, flags, method, time, date, crc, csize, usize, nlen, xlen, clen, _, _, attr, lho =
            data.byteslice(p + 4, 42).unpack('vvvvvvVVVvvvvvVV')
          name = data.byteslice(p + 46, nlen)
          l = base + lho
          lnlen, lxlen = data.byteslice(l + 26, 4).unpack('vv')
          body = data.byteslice(l + 30 + lnlen + lxlen, csize)
          out << { name: name, method: method, flags: flags, crc: crc, csize: csize, usize: usize, time: time,
                   date: date, attr: attr, data: body }
          p += 46 + nlen + xlen + clen
        end
        out
      end

      def inflate(e)
        return e[:data] if e[:method].zero?

        z = Zlib::Inflate.new(-Zlib::MAX_WBITS)
        s = z.inflate(e[:data])
        z.close
        s
      end

      def deflate(raw)
        z = Zlib::Deflate.new(Zlib::DEFAULT_COMPRESSION, -Zlib::MAX_WBITS)
        s = z.deflate(raw, Zlib::FINISH)
        z.close
        s
      end

      # Writes +dst+: +src+ stamped as +year+. Returns {from:, to:, materials_without_pbr:}.
      def convert(src, dst, year)
        raise InvalidParams, 'write the converted model to a new file' if File.expand_path(src) == File.expand_path(dst)

        build = build_for(year)
        data = File.binread(src)
        title, pos = read_utf16(data, 0)
        raise InvalidParams, "#{File.basename(src)} is not a SketchUp model" unless title == 'SketchUp Model'

        old, pos = read_utf16(data, pos)
        z0 = data.index("PK\x03\x04".b, pos) or raise InvalidParams, 'not in the 2021+ zip format (SketchUp 2020 or older)'
        stripped = 0
        list = entries(data, z0).map do |e|
          raw = nil
          if e[:name] == 'meta/meta.dat'
            raw = patch_meta(inflate(e), build)
          elsif year.to_i < PBR_SINCE && e[:name].end_with?('material.xml')
            orig = inflate(e)
            new = strip_pbr(orig.dup.force_encoding('BINARY'))
            if new != orig
              stripped += 1
              raw = new
            end
          end
          next e unless raw

          e.merge(method: 8, crc: Zlib.crc32(raw), usize: raw.bytesize, data: deflate(raw), flags: e[:flags] & ~0x08)
        end
        header = utf16('SketchUp Model') + utf16("{#{build}}") + data.byteslice(pos, z0 - pos)
        File.open(dst, 'wb') do |f|
          f.write(header)
          cdir = +''.b
          off = 0
          list.each do |e|
            name = e[:name].b
            local = ['PK'.b, 0x0403, 20, e[:flags] & ~0x08, e[:method], e[:time], e[:date], e[:crc], e[:data].bytesize,
                     e[:usize], name.bytesize, 0].pack('a2vvvvvvVVVvv') + name
            f.write(local)
            f.write(e[:data])
            cdir << (['PK'.b, 0x0201, 20, 20, e[:flags] & ~0x08, e[:method], e[:time], e[:date], e[:crc], e[:data].bytesize,
                      e[:usize], name.bytesize, 0, 0, 0, 0, e[:attr], off].pack('a2vvvvvvvVVVvvvvvVV') + name)
            off += local.bytesize + e[:data].bytesize
          end
          f.write(cdir)
          f.write(['PK'.b, 0x0605, 0, 0, list.size, list.size, cdir.bytesize, off, 0].pack('a2vvvvvVVv'))
        end
        { 'from' => old.delete('{}'), 'to' => build, 'materials_without_pbr' => stripped, 'path' => dst }
      end

      # Extensions > Plomada > Convert file version...
      def dialog
        src = UI.openpanel('Model to convert', Sketchup.active_model.path, 'SketchUp|*.skp||')
        return unless src

        from = read_version(src)
        years = BUILDS.keys.map(&:to_s)
        res = UI.inputbox(['Save it as SketchUp'], [years.first], [years.join('|')],
                          "Convert version (this file: #{from})")
        return unless res

        year = res[0].to_i
        dst = src.sub(/\.skp\z/i, "_#{year}.skp")
        r = convert(src, dst, year)
        UI.messagebox("Saved #{File.basename(dst)}\nVersion #{r['from']} -> #{r['to']}" \
                      "#{r['materials_without_pbr'].positive? ? "\n#{r['materials_without_pbr']} materials without 2025 PBR" : ''}")
      rescue InvalidParams, SystemCallError => e
        UI.messagebox("Could not convert: #{e.message}")
      end
    end
  end
end
