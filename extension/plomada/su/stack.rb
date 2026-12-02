# frozen_string_literal: true

require 'json'
require_relative 'kit'
require_relative 'storeys'
require_relative '../plan'
require_relative '../jobs'

module Plomada
  module SU
    # 0.7: floors built side by side (each where the sheet draws it) stacked into one building. The bridge
    # finds each floor's plan offset from its columns; this job moves every entity of the floor (its Plomada
    # groups and its underlay) by that offset and up to its elevation, records the new elevation, makes the
    # copies a typical floor stands for (N09-13 -> N10..N13), and takes the site's trees and shrubs off every
    # floor but the ground one: a sheet redraws the garden on each plan as context, a building must not carry
    # it on its roofs.
    module Stack
      SITE_PLANTS = /\AVEG_(ARBOL|PALMERA|ARBUSTO)/

      module_function

      def job(params, ctx)
        model = ctx.model
        moves = params['moves']
        raise InvalidParams, 'moves must be a non-empty list' unless moves.is_a?(Array) && !moves.empty?

        site = params['site_storey']
        known = Storeys.list(model).map { |s| s['name'] }
        moves.each do |m|
          raise InvalidParams, "storey #{m['storey'].inspect} is not in the model; storeys are #{known.join(', ')}" unless known.include?(m['storey'])
        end
        stacked = moves.map { |m| m['storey'] }.select { |n| stacked?(model, n) }
        unless stacked.empty?
          raise InvalidParams, "storeys #{stacked.join(', ')} are already stacked: their columns were merged and moved, so "                                'they cannot be aligned again; stack from the side-by-side model (save_model(path=...) first)'
        end
        state = { moved: 0, copies: 0, dropped: 0, merged: 0 }
        units = moves.map do |m|
          ["stack #{m['storey']}", lambda {
            ents = Storeys.entities(model, m['storey'])
            unless m['storey'] == site
              # the site's plants, and anything a floor's sheet draws outside every slab of that floor
              # (context: the garden, the trees of the street), would float in a building
              floor = Geom::BoundingBox.new
              ents.each { |e| floor.add(e.bounds) if SU.kind(e) == 'slab' }
              doomed = ents.select do |e|
                SU.kind(e) == 'object' && (site_plant?(e) || (!floor.empty? && !over?(floor, e.bounds.center)))
              end
              unless doomed.empty?
                model.entities.erase_entities(doomed)
                state[:dropped] += doomed.size
              end
              ents = Storeys.entities(model, m['storey'])
            end
            current = storey_elevation(model, m['storey'])
            dz = m['elevation'].to_f - current
            v = Geom::Vector3d.new(m['dx'].to_f.mm, m['dy'].to_f.mm, dz.mm)
            model.entities.transform_entities(Geom::Transformation.translation(v), ents) unless ents.empty?
            set_elevation(model, m['storey'], m['elevation'].to_f)
            state[:moved] += ents.size
            (m['copies'] || []).each do |c|
              copy_storey(model, ents, m['storey'], c['name'], c['elevation'].to_f - m['elevation'].to_f)
              state[:copies] += 1
            end
          }]
        end
        if params['merge_columns'] != false
          units << ['merge columns', -> { state[:merged] = merge_columns(model) }]
        end
        if params['hide_underlays'] != false
          units << ['hide underlays', -> { (model.layers['Referencia_CAD'] || SU.tag(model, 'Referencia_CAD')).visible = false }]
        end
        UnitJob.new('Plomada: stack storeys', units) do
          { 'storeys' => moves.size, 'entities_moved' => state[:moved], 'copies' => state[:copies],
            'columns_merged' => state[:merged],
            'site_plants_removed' => state[:dropped] }
        end
      end

      def over?(box, pt, grow = 300.0.mm)
        pt.x.between?(box.min.x - grow, box.max.x + grow) && pt.y.between?(box.min.y - grow, box.max.y + grow)
      end

      # Columns at one grid position on consecutive floors become one continuous column: the widest of the
      # stack, stretched from the lowest base to the highest top (a sheet draws a column a little differently
      # on each plan; stacked, the pieces read as a column chopped per floor). A gap of more than a slab
      # between two pieces starts a new column. Returns how many pieces were merged away.
      def merge_columns(model, tol = 500.0.mm, gap = 400.0.mm)
        cols = model.entities.grep(Sketchup::Group).select { |g| g.valid? && SU.kind(g) == 'column' }
        clusters = []
        cols.each do |g|
          c = g.bounds.center
          cl = clusters.find { |k| k[:c].distance([c.x, c.y, 0]) <= tol }
          cl ? cl[:g] << g : clusters << { c: Geom::Point3d.new(c.x, c.y, 0), g: [g] }
        end
        merged = 0
        clusters.each do |cl|
          chains = []
          cl[:g].sort_by { |g| g.bounds.min.z }.each do |g|
            last = chains.last
            if last && g.bounds.min.z <= last.map { |x| x.bounds.max.z }.max + gap
              last << g
            else
              chains << [g]
            end
          end
          chains.each do |ch|
            next if ch.size < 2

            keep = ch.max_by { |g| g.bounds.width * g.bounds.height }
            z0 = ch.map { |g| g.bounds.min.z }.min
            z1 = ch.map { |g| g.bounds.max.z }.max
            b = keep.bounds
            base = Geom::Point3d.new(b.center.x, b.center.y, b.min.z)
            k = (z1 - z0) / b.depth
            keep.transform!(Geom::Transformation.translation(Geom::Vector3d.new(0, 0, z0 - b.min.z)))
            keep.transform!(Geom::Transformation.scaling(Geom::Point3d.new(base.x, base.y, z0), 1.0, 1.0, k))
            gone = ch - [keep]
            model.entities.erase_entities(gone)
            merged += gone.size
          end
        end
        merged
      end

      def site_plant?(e)
        raw = e.get_attribute(DICT, 'record')
        rec = raw ? JSON.parse(raw) : {}
        rec['model'].to_s.match?(SITE_PLANTS)
      rescue JSON::ParserError
        false
      end

      def stacked?(model, name)
        Storeys.entities(model, name).any? do |g|
          next false unless SU.kind(g) == 'walls'

          raw = g.get_attribute(DICT, 'storey_settings')
          raw && JSON.parse(raw)['stacked'] == true
        end
      end

      def storey_elevation(model, name)
        s = Storeys.list(model).find { |x| x['name'] == name }
        s ? s['elevation'].to_f : 0.0
      end

      def set_elevation(model, name, elevation)
        Storeys.entities(model, name).each do |g|
          next unless SU.kind(g) == 'walls'

          raw = g.get_attribute(DICT, 'storey_settings')
          settings = raw ? JSON.parse(raw) : { 'name' => name }
          settings['elevation'] = elevation
          settings['elevation_mode'] = 'explicit'
          settings['stacked'] = true
          g.set_attribute(DICT, 'storey_settings', JSON.generate(settings))
        end
      end

      # The floor's entities copied dz above it as storey +name+ (group names re-prefixed, storey attributes
      # rewritten, so get_plan and the edit tools see the copy as a floor of its own).
      def copy_storey(model, ents, from, name, dz)
        t = Geom::Transformation.translation(Geom::Vector3d.new(0, 0, dz.mm))
        ents.each do |e|
          next unless e.valid?

          c = if e.is_a?(Sketchup::Group)
                e.copy
              elsif e.respond_to?(:definition)
                model.entities.add_instance(e.definition, e.transformation)
              end
          next unless c

          c.transform!(t)
          c.layer = e.layer
          c.name = e.name.sub(/\A#{Regexp.escape(from)}_/, "#{name}_") if e.respond_to?(:name) && e.name
          dict = e.attribute_dictionary(DICT)
          dict&.each_pair { |k, v| c.set_attribute(DICT, k, v) }
          c.set_attribute(DICT, 'storey', name)
          next unless SU.kind(c) == 'walls'

          raw = c.get_attribute(DICT, 'storey_settings')
          settings = raw ? JSON.parse(raw) : {}
          settings['name'] = name
          settings['elevation'] = settings.fetch('elevation', 0.0).to_f + dz
          c.set_attribute(DICT, 'storey_settings', JSON.generate(settings))
        end
      end
    end
  end
end
