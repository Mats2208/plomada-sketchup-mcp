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
        state = { moved: 0, copies: 0, dropped: 0 }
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
        if params['hide_underlays'] != false
          units << ['hide underlays', -> { (model.layers['Referencia_CAD'] || SU.tag(model, 'Referencia_CAD')).visible = false }]
        end
        UnitJob.new('Plomada: stack storeys', units) do
          { 'storeys' => moves.size, 'entities_moved' => state[:moved], 'copies' => state[:copies],
            'site_plants_removed' => state[:dropped] }
        end
      end

      def over?(box, pt, grow = 300.0.mm)
        pt.x.between?(box.min.x - grow, box.max.x + grow) && pt.y.between?(box.min.y - grow, box.max.y + grow)
      end

      def site_plant?(e)
        raw = e.get_attribute(DICT, 'record')
        rec = raw ? JSON.parse(raw) : {}
        rec['model'].to_s.match?(SITE_PLANTS)
      rescue JSON::ParserError
        false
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
