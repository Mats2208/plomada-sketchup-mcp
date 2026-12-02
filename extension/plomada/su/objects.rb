# frozen_string_literal: true

require 'json'
require_relative 'kit'
require_relative 'library'
require_relative '../geometry'

module Plomada
  module SU
    # Objects (0.7, tag Mobiliario): every block of an architect's drawing that
    # stands in the room (a seat, a desk, a WC, a piano, a plant), one group per
    # object (N00_objeto_<id>) where the block is drawn. With a library model
    # mapped to the block name (designcenter section, or the record's model key)
    # the model is scaled into the block's own footprint box and turned with
    # the block; otherwise the block outline is extruded from z to z + height
    # (trees and plants get a trunk or a pot under their canopy).
    module Objects
      SANITARY = %w[toilet basin shower].freeze
      GREEN = %w[tree plant].freeze
      FITS = %w[footprint real stretch].freeze
      TABLES = %w[table].freeze
      TABLE_TOP_MM = 25.0
      TUBE_MM = 40.0

      module_function

      def build(model, storey, rec, library_dir, warnings)
        g = SU.group_on(model, model.entities, SU.group_name(storey, "objeto_#{rec['id']}"), 'Mobiliario', nil)
        entry = library_dir && Library.entry(library_dir, 'designcenter', rec['model'] || rec['name'])
        source = 'massing'
        if entry
          begin
            place_model(model, g.entities, entry, placed(rec))
            source = 'library'
          rescue StandardError => e
            warnings << "object #{rec['id']} (#{rec['name']}): library model failed (#{e.message}); massing used"
            g.entities.clear!
          end
        end
        massing(model, g, rec) if source == 'massing'
        # An empty group is deleted by SketchUp on its next idle tick, which the job runner reads as someone
        # else changing the model: never leave one behind.
        g.entities.grep(Sketchup::Group).each { |sub| sub.erase! if sub.valid? && sub.entities.size.zero? }
        if g.entities.size.zero?
          g.erase!
          warnings << "object #{rec['id']} (#{rec['name']}): its outline builds no faces; skipped"
          return nil
        end
        g.name = SU.group_name(storey, "objeto_#{rec['id']}")
        SU.set_attrs(g, 'kind' => 'object', 'id' => rec['id'], 'storey' => storey, 'name' => rec['name'],
                        'source' => source, 'record' => JSON.generate({ 'v' => 1, 'kind' => 'object' }.merge(rec)))
      end

      # A record with its insert and block box places the model in that box;
      # one with only an outline (an insert far from its drawing) centres it
      # on the outline's box, unturned.
      def placed(rec)
        return rec if rec['box'] && rec['at']

        xs = rec['outline'].map { |p| p[0].to_f }
        ys = rec['outline'].map { |p| p[1].to_f }
        w = xs.max - xs.min
        d = ys.max - ys.min
        rec.merge('at' => [(xs.min + xs.max) / 2.0, (ys.min + ys.max) / 2.0], 'rotation' => 0.0,
                  'box' => [-w / 2.0, -d / 2.0, w / 2.0, d / 2.0])
      end

      # The model's footprint (after the map's rot) scaled into the block box,
      # centred on it: footprint keeps proportions (default), stretch fills the
      # box in x and y, real keeps the model's own size times scale.
      def place_model(model, entities, entry, rec)
        defn = Library.definition_for(model, entry)
        faces = Library.face_count(defn)
        budget = CONFIG[:object_face_budget]
        if faces > budget
          # one object over the budget, copied a few dozen times, makes a model lag on any computer
          raise InvalidParams, "#{File.basename(entry[:path])} has #{faces} faces (budget #{budget}): use a lighter model"
        end
        bb = defn.bounds
        bmin = SU.to_mm(bb.min)
        bmax = SU.to_mm(bb.max)
        size = [0, 1, 2].map { |k| bmax[k] - bmin[k] }
        raise InvalidParams, 'library component is empty' if size[0] <= 0 || size[1] <= 0

        # the map's rot turns the model's front (-y) to the block's front; a mirrored insert mirrors that front:
        # on x the turn becomes -rot, on y 180 - rot
        rot = case rec['mirror']
              when 'x' then -entry[:rot].to_f
              when 'y' then 180.0 - entry[:rot].to_f
              else entry[:rot].to_f
              end % 360
        sx, sy = (rot % 180).zero? ? [size[0], size[1]] : [size[1], size[0]]
        x0, y0, x1, y1 = rec['box']
        w = x1 - x0
        d = y1 - y0
        fit = entry[:value]['fit']
        fit = 'footprint' unless FITS.include?(fit)
        scale = case fit
                when 'real' then [entry[:scale]] * 3
                when 'stretch'
                  kx = w / sx
                  ky = d / sy
                  kx, ky = ky, kx unless (rot % 180).zero?
                  [kx, ky, 1.0] # stretched in plan, at its own height
                else
                  k = [w / sx, d / sy].min
                  [k, k, k]
                end
        centre = Geom::Vector3d.new(-((bmin[0] + bmax[0]) / 2.0).mm, -((bmin[1] + bmax[1]) / 2.0).mm, -bmin[2].mm)
        t = Geom::Transformation.translation(Geom::Vector3d.new(rec['at'][0].mm, rec['at'][1].mm, (rec['z'].to_f + entry[:z].to_f).mm)) *
            Geom::Transformation.rotation(ORIGIN, Z_AXIS, rec['rotation'].to_f.degrees) *
            Geom::Transformation.translation(Geom::Vector3d.new(((x0 + x1) / 2.0).mm, ((y0 + y1) / 2.0).mm, 0)) *
            Geom::Transformation.rotation(ORIGIN, Z_AXIS, rot.degrees) *
            Geom::Transformation.scaling(ORIGIN, scale[0], scale[1], scale[2]) *
            Geom::Transformation.translation(centre)
        inst = entities.add_instance(defn, t)
        inst.name = rec['name'].to_s
        inst
      end

      def massing(model, g, rec)
        ring = Geometry.ccw_ring(Geometry::Arc.polyline(rec['outline'], closed: true))
        z0 = rec['z'].to_f
        z1 = z0 + rec['height'].to_f
        cat = rec['category'].to_s
        if GREEN.include?(cat)
          cx, cy = centroid(ring)
          stem = cat == 'tree' ? 300.0 : [radius(ring, cx, cy) * 0.7, 150.0].max
          stem_top = z0 + ((z1 - z0) * (cat == 'tree' ? 0.45 : 0.35))
          base = square(cx, cy, stem)
          add(model, g, Geometry.prism_faces(base, z0, stem_top), cat == 'tree' ? 'MAT_madera' : 'MAT_hormigon')
          add(model, g, Geometry.prism_faces(ring, stem_top, z1), 'MAT_vegetacion')
        elsif TABLES.include?(cat)
          table(model, g, ring, z0, z1)
        else
          mat = SANITARY.include?(cat) ? 'MAT_sanitario' : rec['material'] || 'MAT_mobiliario'
          add(model, g, Geometry.prism_faces(ring, z0, z1), mat)
        end
      end

      # A table or a desk, not a box (0.7): a 25 mm top of the drawn outline on a sled frame of 40 mm black
      # tube at each end (two legs, a foot runner and a rail under the top), set in the outline's own axes (its
      # longest edge), so desks drawn side by side read as single desks joined.
      def table(model, g, ring, z0, z1)
        top = TABLE_TOP_MM
        add(model, g, Geometry.prism_faces(ring, z1 - top, z1), 'MAT_tablero')
        u, v, o, (u0, u1, v0, v1) = axes(ring)
        t = TUBE_MM
        under = z1 - top
        [u0 + 60.0, u1 - 60.0 - t].each do |ua|
          ub = ua + t
          legs = [[v0 + 40.0, v0 + 40.0 + t], [v1 - 40.0 - t, v1 - 40.0]]
          legs.each { |va, vb| add(model, g, box(o, u, v, ua, ub, va, vb, z0, under), 'MAT_metal') }
          add(model, g, box(o, u, v, ua, ub, v0 + 40.0, v1 - 40.0, z0, z0 + t), 'MAT_metal')
          add(model, g, box(o, u, v, ua, ub, v0 + 40.0, v1 - 40.0, under - t, under), 'MAT_metal')
        end
      end

      # The outline's own axes: u along its longest edge, v across, origin and extents [u0, u1, v0, v1].
      def axes(ring)
        a, b = ring.each_with_index.map { |p, i| [p, ring[(i + 1) % ring.size]] }
                   .max_by { |p, q| Math.hypot(q[0] - p[0], q[1] - p[1]) }
        len = Math.hypot(b[0] - a[0], b[1] - a[1])
        u = [(b[0] - a[0]) / len, (b[1] - a[1]) / len]
        v = [-u[1], u[0]]
        us = ring.map { |p| ((p[0] - a[0]) * u[0]) + ((p[1] - a[1]) * u[1]) }
        vs = ring.map { |p| ((p[0] - a[0]) * v[0]) + ((p[1] - a[1]) * v[1]) }
        [u, v, a, [us.min, us.max, vs.min, vs.max]]
      end

      def box(o, u, v, ua, ub, va, vb, z0, z1)
        pt = ->(s, t) { [o[0] + (u[0] * s) + (v[0] * t), o[1] + (u[1] * s) + (v[1] * t)] }
        Geometry.prism_faces(Geometry.ccw_ring([pt.call(ua, va), pt.call(ub, va), pt.call(ub, vb), pt.call(ua, vb)]), z0, z1)
      end

      def add(model, g, faces, mat)
        sub = g.entities.add_group
        sub.material = SU.material(model, mat)
        SU.add_faces(sub.entities, SU.faces_from_loops(faces), always_build: true)
        SU.soften(sub.entities)
        sub
      end

      def centroid(ring)
        n = ring.size.to_f
        [ring.sum { |p| p[0] } / n, ring.sum { |p| p[1] } / n]
      end

      def radius(ring, cx, cy) = ring.map { |p| Math.hypot(p[0] - cx, p[1] - cy) }.min.to_f

      def square(cx, cy, side)
        h = side / 2.0
        [[cx - h, cy - h], [cx + h, cy - h], [cx + h, cy + h], [cx - h, cy + h]]
      end
    end

    # The CAD drawing laid flat under the model (0.7): edges in one group,
    # <name>_calco on tag Referencia_CAD, at height z. Replaces the previous
    # underlay of that name.
    module Underlay
      BATCH = 3000

      module_function

      def job(params, _ctx)
        model = Sketchup.active_model
        name = Plan.text(params['name'], 'name')
        z = params['z'].nil? ? 5.0 : Plan.number(params['z'], 'z')
        segs = params['segments']
        raise InvalidParams, 'segments must be a non-empty list of [x0, y0, x1, y1]' unless segs.is_a?(Array) && !segs.empty?

        gname = "#{name}_calco"
        state = { group: nil, edges: 0 }
        units = []
        make_group = lambda {
          SU.ensure_tags(model)
          old = model.entities.grep(Sketchup::Group).select { |g| g.valid? && SU.kind(g) == 'underlay' && g.name == gname }
          model.entities.erase_entities(old) unless old.empty?
          g = model.entities.add_group
          g.name = gname
          g.layer = SU.tag(model, 'Referencia_CAD')
          SU.set_attrs(g, 'kind' => 'underlay', 'storey' => name)
          g
        }
        segs.each_slice(BATCH).with_index do |batch, i|
          units << ["underlay lines #{i * BATCH + 1}-#{i * BATCH + batch.size}", lambda {
            state[:group] = make_group.call if state[:group].nil? || !state[:group].valid?
            ents = state[:group].entities
            pairs = batch.filter_map do |s|
              next unless s.is_a?(Array) && s.size == 4

              a = Geom::Point3d.new(s[0].to_f.mm, s[1].to_f.mm, z.mm)
              b = Geom::Point3d.new(s[2].to_f.mm, s[3].to_f.mm, z.mm)
              a.distance(b) < 0.5.mm ? nil : [a, b]
            end
            if ents.respond_to?(:build) # SketchUp 2022+: no merging per edge, fast for thousands of lines
              ents.build { |bld| pairs.each { |a, b| bld.add_edge(a, b) } }
            else
              pairs.each { |a, b| ents.add_line(a, b) }
            end
            state[:edges] += pairs.size
          }]
        end
        UnitJob.new("Plomada: underlay #{name}", units) do
          { 'group' => gname, 'edges' => state[:edges], 'tag' => 'Referencia_CAD', 'z' => z }
        end
      end
    end

    # Saving without dialogs (0.7): SketchUp 2025 asks "Purge Unused?" on save
    # when anything is unused, and a modal dialog stops the pump; saving inside
    # an undo operation can hang. So: purge first, then save on the next idle
    # tick, outside every operation. The bridge waits for model.modified? false.
    module Saver
      module_function

      def schedule(model, params)
        path = params['path']
        if path.nil?
          raise InvalidParams, 'the model has never been saved: give path' if model.path.to_s.empty?
        else
          path = Plan.text(path, 'path')
          raise InvalidParams, "path must end in .skp, got #{path.inspect}" unless path.downcase.end_with?('.skp')
        end
        purge = params['purge'] != false
        UI.start_timer(0.05, false) do
          if purge
            model.definitions.purge_unused
            model.materials.purge_unused
            model.styles.purge_unused if model.styles.respond_to?(:purge_unused)
            model.layers.purge_unused if model.layers.respond_to?(:purge_unused)
            model.environments.purge_unused if model.respond_to?(:environments) && model.environments.respond_to?(:purge_unused)
          end
          path ? model.save(path) : model.save
        end
        { 'scheduled' => true, 'path' => path || model.path, 'purge' => purge }
      end
    end
  end
end
